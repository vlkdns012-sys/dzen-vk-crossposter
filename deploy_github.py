#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Публикация проекта на GitHub без git: через GitHub REST API.

Что делает:
  1. Создаёт репозиторий в аккаунте владельца токена (по умолчанию vlkdns012-sys).
  2. Загружает crosspost.py, config.json, workflow и README.
  3. Записывает VK_TOKEN и VK_USER_TOKEN в GitHub Secrets (если установлен PyNaCl).
  4. Запускает workflow вручную для проверки.

Требуется:
  - GITHUB_TOKEN — classic PAT со scopes: repo, workflow
    (или fine-grained: Contents RW, Workflows RW, Secrets RW, Administration RW)
  - VK_TOKEN — ключ доступа сообщества ВК с правом wall
  - VK_USER_TOKEN — пользовательский ключ с правами photos, wall, offline (для обложек)

Запуск:
  pip install -r requirements-deploy.txt
  python deploy_github.py
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://api.github.com"
WORKFLOW_FILE = ".github/workflows/crosspost.yml"

FILES = [
    "crosspost.py",
    "deploy_github.py",
    "README.md",
    "requirements.txt",
    "requirements-deploy.txt",
    ".env.example",
    ".gitignore",
    "tests/test_crosspost.py",
    WORKFLOW_FILE,
]
# Эти файлы создаются только при первом деплое, чтобы не затереть живые данные.
CREATE_ONLY = ["config.json", "state.json"]


def log(message: str) -> None:
    print(message, flush=True)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


def gh(method: str, path: str, token: str, payload=None, *, ok=(200, 201, 204)):
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "dzen-vk-crossposter-deploy",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read().decode("utf-8")
            return response.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(body)
        except json.JSONDecodeError:
            detail = {"message": body}
        raise GitHubError(exc.code, detail.get("message") or body) from exc


def get_file_sha(token: str, owner: str, repo: str, path: str, branch: str):
    url = f"/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(branch)}"
    try:
        _, data = gh("GET", url, token)
        return data.get("sha")
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise


def put_file(token: str, owner: str, repo: str, branch: str, path: str,
             content: bytes, message: str, *, only_if_missing: bool = False) -> bool:
    sha = get_file_sha(token, owner, repo, path, branch)
    if sha and only_if_missing:
        log(f"  = {path} уже существует — не трогаем")
        return False

    payload = {
        "message": message,
        "content": base64.b64encode(content).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    gh("PUT", f"/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}", token, payload)
    log(f"  + {path}")
    return True


def encrypt_secret(public_key_b64: str, value: str) -> str:
    from nacl import encoding, public  # type: ignore

    public_key = public.PublicKey(public_key_b64.encode("ascii"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(public_key)
    encrypted = sealed_box.encrypt(value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("ascii")


def set_secret(token: str, owner: str, repo: str, name: str, value: str) -> None:
    _, data = gh("GET", f"/repos/{owner}/{repo}/actions/secrets/public-key", token)
    encrypted = encrypt_secret(data["key"], value)
    gh(
        "PUT",
        f"/repos/{owner}/{repo}/actions/secrets/{name}",
        token,
        {"encrypted_value": encrypted, "key_id": data["key_id"]},
    )
    log(f"  + секрет {name}")


def dispatch_workflow(token: str, owner: str, repo: str, branch: str) -> bool:
    payload = {"ref": branch, "inputs": {"dry_run": False}}
    for attempt in range(1, 7):
        try:
            gh("POST", f"/repos/{owner}/{repo}/actions/workflows/crosspost.yml/dispatches", token, payload)
            return True
        except GitHubError as exc:
            if exc.status in (404, 422) and attempt < 6:
                time.sleep(5)
                continue
            log(f"  ! не удалось запустить workflow: {exc}")
            return False
    return False


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    load_dotenv(ROOT / ".env")

    parser = argparse.ArgumentParser(description="Задеплоить кросспостер на GitHub")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPO", "dzen-vk-crossposter"))
    parser.add_argument("--private", action="store_true", help="создать приватный репозиторий")
    parser.add_argument("--skip-secrets", action="store_true", help="не записывать VK_TOKEN в Secrets")
    parser.add_argument("--force-config", action="store_true", help="перезаписать config.json в репозитории")
    parser.add_argument("--no-dispatch", action="store_true", help="не запускать workflow сразу")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    vk_token = os.environ.get("VK_TOKEN", "").strip()
    if not token:
        log("ОШИБКА: задайте GITHUB_TOKEN (в .env или переменной окружения).")
        return 2
    if not vk_token and not args.skip_secrets:
        log("ОШИБКА: задайте VK_TOKEN (ключ доступа сообщества ВК) или --skip-secrets.")
        return 2

    try:
        _, user = gh("GET", "/user", token)
    except GitHubError as exc:
        log(f"ОШИБКА авторизации GitHub: {exc}")
        return 2

    owner = user["login"]
    repo = args.repo
    log(f"Аккаунт GitHub: {owner}")
    log(f"Репозиторий: {owner}/{repo}")

    # 1. Репозиторий
    try:
        gh(
            "POST",
            "/user/repos",
            token,
            {
                "name": repo,
                "description": "Кросспостинг из Дзена в сообщество ВКонтакте",
                "private": bool(args.private),
                "auto_init": True,
                "has_issues": False,
                "has_wiki": False,
                "has_projects": False,
            },
        )
        log("  + репозиторий создан")
    except GitHubError as exc:
        if exc.status == 422:
            log("  = репозиторий уже существует, обновляем файлы")
        elif exc.status == 403:
            log(f"ОШИБКА: токену не хватает прав на создание репозитория ({exc})")
            return 2
        else:
            log(f"ОШИБКА: {exc}")
            return 2

    _, repo_info = gh("GET", f"/repos/{owner}/{repo}", token)
    branch = repo_info.get("default_branch") or "main"
    log(f"  ветка: {branch}")

    # 2. Файлы
    log("Загрузка файлов:")
    for relative in FILES:
        path = ROOT / relative
        if not path.is_file():
            log(f"  ! пропущен {relative}: файл не найден")
            continue
        try:
            put_file(
                token, owner, repo, branch, relative,
                path.read_bytes(),
                f"Update {relative}",
            )
        except GitHubError as exc:
            if relative == WORKFLOW_FILE and exc.status == 404:
                log("  ! токену не хватает scope 'workflow' — добавьте его и повторите")
                continue
            log(f"ОШИБКА при загрузке {relative}: {exc}")
            return 2

    for relative in CREATE_ONLY:
        path = ROOT / relative
        if not path.is_file():
            continue
        only_if_missing = not (relative == "config.json" and args.force_config)
        put_file(
            token, owner, repo, branch, relative, path.read_bytes(),
            f"Create {relative}", only_if_missing=only_if_missing,
        )

    # 3. Секреты
    if not args.skip_secrets:
        log("Секреты GitHub:")
        try:
            set_secret(token, owner, repo, "VK_TOKEN", vk_token)
        except ImportError:
            log("  ! PyNaCl не установлен. Выполните: pip install -r requirements-deploy.txt")
            log(f"  ! затем добавьте секрет вручную: https://github.com/{owner}/{repo}/settings/secrets/actions")
        except GitHubError as exc:
            log(f"  ! не удалось записать секрет: {exc}")
            log(f"  ! добавьте VK_TOKEN вручную: https://github.com/{owner}/{repo}/settings/secrets/actions")
        vk_user_token = os.environ.get("VK_USER_TOKEN", "").strip()
        if vk_user_token:
            try:
                set_secret(token, owner, repo, "VK_USER_TOKEN", vk_user_token)
            except ImportError:
                log("  ! PyNaCl не установлен — VK_USER_TOKEN не записан")
            except GitHubError as exc:
                log(f"  ! не удалось записать VK_USER_TOKEN: {exc}")
                log("  ! добавьте VK_USER_TOKEN вручную в Secrets")
        else:
            log("  = VK_USER_TOKEN не задан — обложки работать не будут")
    else:
        log("Секреты: пропущены (--skip-secrets).")

    # 4. Первый запуск
    if not args.no_dispatch:
        log("Запуск workflow...")
        if dispatch_workflow(token, owner, repo, branch):
            log("  + запущен первый прогон (dry_run=false)")
        else:
            log("  ! workflow пока не зарегистрирован GitHub. Запустите его вручную через вкладку Actions.")

    log("")
    log(f"Готово: https://github.com/{owner}/{repo}")
    log(f"Actions:  https://github.com/{owner}/{repo}/actions")
    log(f"Secrets:  https://github.com/{owner}/{repo}/settings/secrets/actions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
