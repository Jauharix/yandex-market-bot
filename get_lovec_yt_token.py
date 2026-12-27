#!/usr/bin/env python3
"""Interactive 1-click OAuth2 setup for the «Ловец Скидок | Яндекс Маркет» YouTube channel.

Reads YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET from omnifactory/.env (never copies
the CS2 YOUTUBE_REFRESH_TOKEN!), requests youtube.upload + youtube.readonly, verifies
the authorized channel name via channels.list(mine=True), and saves credentials to
/home/deploy/projects/yandex-market-bot/.env.yt_test with 0600 permissions.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

OMNIFACTORY_ENV = Path("/home/deploy/projects/omnifactory/.env")
OUTPUT_ENV = Path("/home/deploy/projects/yandex-market-bot/.env.yt_test")

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
CHANNELS_ENDPOINT = "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly"
)
DEFAULT_REDIRECT_URI = "http://localhost:8080/"
CS2_MARKERS = ("cs2", "steamspread", "skinspread", "кс2", "скин")


def _read_dotenv(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def load_oauth_app_creds(env_path: Path = OMNIFACTORY_ENV) -> Tuple[str, str]:
    if not env_path.is_file():
        raise FileNotFoundError(f"Файл {env_path} не найден")
    data = _read_dotenv(env_path)
    cid = data.get("YOUTUBE_CLIENT_ID", "").strip()
    csec = data.get("YOUTUBE_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        raise ValueError(f"В {env_path} отсутствуют YOUTUBE_CLIENT_ID или YOUTUBE_CLIENT_SECRET")
    return cid, csec


def build_auth_url(client_id: str, redirect_uri: str = DEFAULT_REDIRECT_URI) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
    }
    return f"{AUTH_ENDPOINT}?{urlencode(params)}"


def extract_code(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Пустой код или redirect URL")
    if text.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(text).query)
        codes = qs.get("code")
        if not codes or not codes[0].strip():
            err = (qs.get("error") or ["missing code"])[0]
            raise ValueError(f"Не удалось извлечь code из URL ({err})")
        return codes[0].strip()
    return text


def exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str) -> Dict[str, str]:
    body = urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = Request(
        TOKEN_ENDPOINT,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    access_token = str(payload.get("access_token") or "").strip()
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not access_token:
        raise RuntimeError("Google не вернул access_token")
    if not refresh_token:
        raise RuntimeError(
            "Google не вернул refresh_token. Убедитесь, что открываете ссылку с prompt=consent "
            "или отзовите доступ в настройках безопасности Google и повторите."
        )
    return {"access_token": access_token, "refresh_token": refresh_token}


def fetch_channel_info(access_token: str) -> Tuple[str, str]:
    req = Request(
        CHANNELS_ENDPOINT,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    with urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    items = payload.get("items") or []
    if not items:
        raise RuntimeError("В этом Google-аккаунте не найден YouTube-канал (channels.list пуст)")
    ch = items[0]
    ch_id = str(ch.get("id") or "").strip()
    ch_title = str((ch.get("snippet") or {}).get("title") or "").strip()
    return ch_id, ch_title


def write_env_file(
    out_path: Path,
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    channel_id: str,
    channel_title: str,
) -> None:
    content = (
        f"YOUTUBE_CLIENT_ID={client_id}\n"
        f"YOUTUBE_CLIENT_SECRET={client_secret}\n"
        f"YOUTUBE_REFRESH_TOKEN={refresh_token}\n"
        f"YOUTUBE_CHANNEL_ID={channel_id}\n"
        f"YOUTUBE_CHANNEL_TITLE={channel_title}\n"
    )
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(out_path, 0o600)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI)
    parser.add_argument("--print-url-only", action="store_true", help="Только вывести OAuth-ссылку и выйти")
    parser.add_argument("--out", type=Path, default=OUTPUT_ENV)
    parser.add_argument("--allow-any-channel", action="store_true", help="Пропустить проверку на маркеры CS2")
    args = parser.parse_args(argv)

    try:
        cid, csec = load_oauth_app_creds()
        auth_url = build_auth_url(cid, redirect_uri=args.redirect_uri)
        print("Откройте ссылку в браузере и выберите канал «Ловец Скидок | Яндекс Маркет» (НЕ CS2!):\n")
        print(auth_url)
        if args.print_url_only:
            return 0

        print(
            f"\nПосле подтверждения браузер перейдёт на {args.redirect_uri}?code=... "
            "(страница может не открыться — скопируйте полный URL из адресной строки)."
        )
        raw = input("\nВставьте redirect URL или code: ")
        code = extract_code(raw)
        tokens = exchange_code(cid, csec, code, args.redirect_uri)
        ch_id, ch_title = fetch_channel_info(tokens["access_token"])
        print(f"\nАвторизован канал: «{ch_title}» (ID: {ch_id})")

        lower_title = ch_title.lower()
        if not args.allow_any_channel and any(m in lower_title for m in CS2_MARKERS):
            print(
                "ОШИБКА: выбран CS2-канал, а не «Ловец Скидок | Яндекс Маркет». "
                "Файл .env.yt_test НЕ записан.",
                file=sys.stderr,
            )
            return 2

        write_env_file(
            args.out,
            client_id=cid,
            client_secret=csec,
            refresh_token=tokens["refresh_token"],
            channel_id=ch_id,
            channel_title=ch_title,
        )
        print(f"OK: сохранено в {args.out} (права 0600, секреты не выведены).")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
