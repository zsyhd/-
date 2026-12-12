"""Local interactive login helper for creating isolated per-user Telethon v1 sessions.

Run locally in Termux (Android) or your own trusted Linux terminal:
    python login_session.py --user-id 111111111

Login codes and 2FA passwords are NEVER collected inside Telegram bot chats.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from telethon import TelegramClient

from telegram_manager.config import load_dotenv_file, validate_config
from telegram_manager.errors import ConfigError
from telegram_manager.registry import safe_user_session_path


def _restrict_permissions(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


async def login_single_user(expected_user_id: int, dotenv_path: str) -> int:
    load_dotenv_file(dotenv_path)
    try:
        config = validate_config(
            os.environ,
            require_bot_token=False,
            require_allowed_users=True,
        )
    except ConfigError as err:
        print(f"❌ {err}")
        return 1

    if expected_user_id not in config.allowed_user_ids:
        print(
            f"❌ شناسهٔ {expected_user_id} در TG_ALLOWED_USER_IDS فایل .env ثبت نشده است.\n"
            f"شناسه‌های مجاز فعلی: {', '.join(str(x) for x in config.allowed_user_ids)}"
        )
        return 1

    sessions_root = Path(config.sessions_dir).resolve()
    sessions_root.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(sessions_root, 0o700)

    session_base = safe_user_session_path(sessions_root, expected_user_id)
    session_file = Path(f"{session_base}.session")

    print("=" * 64)
    print(f"ورود محلی برای شناسهٔ کاربری: {expected_user_id}")
    print(f"مسیر سشن ایزوله: {session_file}")
    print("توجه امنیتی: فایل سشن حاوی مجوز ورود به حساب تلگرام است.")
    print("بستن برنامه این مجوز را لغو نمی‌کند (برای لغو باید از Devices تلگرام اقدام کنید).")
    print("=" * 64)

    client = TelegramClient(str(session_base), config.api_id, config.api_hash)
    client.flood_sleep_threshold = config.flood_sleep_threshold

    try:
        await client.start()
        me = await client.get_me()
        if me is None or int(me.id) != expected_user_id:
            actual_id = getattr(me, "id", None)
            print(
                f"❌ عدم تطابق حساب! شما برای شناسهٔ {expected_user_id} وارد شدید، "
                f"اما حساب متصل‌شده دارای شناسهٔ {actual_id} است."
            )
            await client.log_out()
            if session_file.exists():
                session_file.unlink()
            print("🛡️ سشن اشتباه برای جلوگیری از تداخل بین دو کاربر حذف شد.")
            return 1

        if session_file.exists():
            _restrict_permissions(session_file, 0o600)

        name = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip()
        username = f"@{me.username}" if getattr(me, "username", None) else "بدون نام کاربری"
        print(f"✅ ورود با موفقیت انجام و تأیید شد: {name} ({username} | ID: {me.id})")
        return 0
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ورود محلی و امن برای ساخت فایل سشن ایزولهٔ هر کاربر"
    )
    parser.add_argument(
        "--user-id",
        type=int,
        required=True,
        help="شناسهٔ عددی تلگرام کاربری که می‌خواهید سشن او ساخته شود",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="مسیر فایل تنظیمات محیطی (پیش‌فرض: .env)",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(login_single_user(args.user_id, args.env)))


if __name__ == "__main__":
    main()
