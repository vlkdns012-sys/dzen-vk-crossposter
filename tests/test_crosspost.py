#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тесты логики кросспостера (без сети)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import crosspost  # noqa: E402


def make_item(index: int, timestamp: int, *, title: str | None = None,
              text: str = "Текст поста", image: str | None = None) -> dict:
    return {
        "publication_id": f"pub-{index}",
        "title": title if title is not None else f"Заголовок {index}",
        "text": text,
        "publication_date": str(timestamp),
        "share_link": f"https://dzen.ru/a/post{index}",
        "image": image,
    }


FEED: list[dict] = []


class FakeVK:
    def __init__(self):
        self.messages: list[tuple[int, str, str | None]] = []

    def wall_post(self, group_id: int, message: str, attachment: str | None) -> int:
        self.messages.append((group_id, message, attachment))
        return len(self.messages)

    def upload_wall_photo(self, *args, **kwargs):
        raise AssertionError("upload_wall_photo не должен вызываться в тестах")


class CrosspostTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config_path = self.dir / "config.json"
        self.state_path = self.dir / "state.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "dzen_channel_id": "test-channel",
                    "vk_group_id": 244108484,
                    "initial_backfill": 2,
                    "max_posts_per_run": 10,
                    "attach_images": False,
                    "dry_run": False,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.fake_vk = FakeVK()
        self.env = mock.patch.dict(os.environ, {"VK_TOKEN": "test-token"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_main(self, *extra):
        with mock.patch.object(crosspost, "fetch_channel_items", lambda *a, **k: list(FEED)), \
             mock.patch.object(crosspost, "VK", lambda *a, **k: self.fake_vk), \
             mock.patch.object(crosspost.time, "sleep", lambda *_: None):
            return crosspost.main(
                ["--config", str(self.config_path), "--state", str(self.state_path), *extra]
            )

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_first_run_posts_only_backfill_and_skips_rest(self):
        global FEED
        FEED = [make_item(i, 1000 + i) for i in range(5)]  # 0 — самый новый

        self.assertEqual(self.run_main(), 0)

        self.assertEqual(len(self.fake_vk.messages), 2)
        self.assertIn("Заголовок 0", self.fake_vk.messages[0][1])
        self.assertIn("Заголовок 1", self.fake_vk.messages[1][1])

        statuses = {key: value["status"] for key, value in self.state()["seen"].items()}
        self.assertEqual(statuses["pub-0"], "posted")
        self.assertEqual(statuses["pub-1"], "posted")
        self.assertEqual(statuses["pub-2"], "skipped")
        self.assertEqual(statuses["pub-4"], "skipped")

    def test_second_run_does_not_repost(self):
        global FEED
        FEED = [make_item(i, 1000 + i) for i in range(5)]
        self.run_main()
        state_after_first = self.state_path.read_bytes()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.fake_vk.messages), 2)
        # Без новых постов state не должен меняться (иначе лишний коммит каждый запуск).
        self.assertEqual(self.state_path.read_bytes(), state_after_first)

    def test_new_post_is_published_once(self):
        global FEED
        FEED = [make_item(i, 1000 + i) for i in range(3)]
        self.run_main()
        published_before = len(self.fake_vk.messages)

        FEED = [make_item(99, 2000), *FEED]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.fake_vk.messages), published_before + 1)
        self.assertIn("Заголовок 99", self.fake_vk.messages[-1][1])

        self.run_main()
        self.assertEqual(len(self.fake_vk.messages), published_before + 1)

    def test_backfill_zero_skips_existing(self):
        global FEED
        FEED = [make_item(i, 1000 + i) for i in range(3)]
        self.assertEqual(self.run_main("--backfill", "0"), 0)
        self.assertEqual(self.fake_vk.messages, [])
        statuses = {value["status"] for value in self.state()["seen"].values()}
        self.assertEqual(statuses, {"skipped"})

    def test_dry_run_does_not_touch_state(self):
        global FEED
        FEED = [make_item(i, 1000 + i) for i in range(3)]
        self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(self.fake_vk.messages, [])
        self.assertFalse(self.state_path.exists())


class MessageTestCase(unittest.TestCase):
    def config(self, **overrides):
        cfg = {
            "message_template": "{title}\n\n{excerpt}\n\nЧитать на Дзене: {link}{hashtags}",
            "max_excerpt": 120,
            "hashtags": "",
        }
        cfg.update(overrides)
        return cfg

    def test_trims_excerpt_at_word_boundary(self):
        item = make_item(1, 1000, text="слово " * 100)
        message = crosspost.build_message(item, self.config(max_excerpt=50))
        self.assertLessEqual(len(message), 200)
        self.assertIn("…", message)
        self.assertNotIn("Читать на Дзене: \n", message)

    def test_empty_title_has_no_leading_blank_lines(self):
        item = make_item(1, 1000, title="", text="Короткий текст")
        message = crosspost.build_message(item, self.config())
        self.assertTrue(message.startswith("Короткий текст"))

    def test_hashtags_are_appended(self):
        item = make_item(1, 1000)
        message = crosspost.build_message(item, self.config(hashtags="психология студенты"))
        self.assertIn("#психология #студенты", message)

    def test_item_key_prefers_publication_id(self):
        item = {"publication_id": "native:abc", "share_link": "https://dzen.ru/a/x"}
        self.assertEqual(crosspost.item_key(item), "native:abc")


if __name__ == "__main__":
    unittest.main(verbosity=2)
