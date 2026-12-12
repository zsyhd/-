"""Runnable Telethon v1 inline-button Telegram Bot runner with isolated per-user sessions.

Each authorized user ID in TG_ALLOWED_USER_IDS is bound strictly to its own local
Telethon user session inside TG_SESSIONS_DIR (created locally via login_session.py).
The bot only responds while this process is running on your trusted Android (Termux)
device or your own Linux server.
"""

from __future__ import annotations

import asyncio
import io
import os
import signal
import sys
from pathlib import Path

from telethon import Button, TelegramClient, events

from telegram_manager.bot_controller import BotResponse, ButtonSpec, TelegramBotController
from telegram_manager.config import AppConfig, load_dotenv_file, validate_config
from telegram_manager.errors import ConfigError, DialogFetchError
from telegram_manager.registry import IsolatedAccountRegistry, safe_user_session_path
from telegram_manager.service import TelegramMembershipService


def _to_telethon_buttons(
    rows: tuple[tuple[ButtonSpec, ...], ...],
) -> list[list[object]] | None:
    if not rows:
        return None
    return [
        [Button.inline(btn.label, btn.callback_data.encode("utf-8")) for btn in row]
        for row in rows
    ]


async def _deliver_response(
    *,
    bot_client: TelegramClient,
    chat_id: int,
    response: BotResponse,
    service_for_flood: TelegramMembershipService | None,
    edit_event: object | None = None,
) -> None:
    """Send text messages, inline buttons, and optional .txt report with FloodWait protection."""
    markup = _to_telethon_buttons(response.buttons)

    async def _run_guarded(call_factory):
        if service_for_flood is not None:
            return await service_for_flood.send_with_flood_control(call_factory)
        return await call_factory()

    if response.document_name and response.document_content is not None:
        file_obj = io.BytesIO(response.document_content.encode("utf-8"))
        file_obj.name = response.document_name
        caption = response.messages[0] if response.messages else "گزارش عضویت‌ها"
        await _run_guarded(
            lambda: bot_client.send_file(
                chat_id,
                file=file_obj,
                caption=caption,
                buttons=markup,
            )
        )
        return

    total = len(response.messages)
    for idx, text in enumerate(response.messages):
        is_last = idx == total - 1
        msg_buttons = markup if is_last else None

        if idx == 0 and total == 1 and edit_event is not None:
            try:
                await _run_guarded(lambda t=text, b=msg_buttons: edit_event.edit(t, buttons=b))
                continue
            except Exception:
                # Fallback to sending a fresh message if message was unchanged or cannot be edited.
                pass

        await _run_guarded(
            lambda t=text, b=msg_buttons: bot_client.send_message(chat_id, t, buttons=b)
        )


async def _connect_isolated_user_clients(
    config: AppConfig,
) -> tuple[list[TelegramClient], dict[int, TelegramMembershipService]]:
    sessions_root = Path(config.sessions_dir).resolve()
    sessions_root.mkdir(parents=True, exist_ok=True)

    user_clients: list[TelegramClient] = []
    services_by_uid: dict[int, TelegramMembershipService] = {}

    for uid in config.allowed_user_ids:
        session_base = safe_user_session_path(sessions_root, uid)
        session_file = Path(f"{session_base}.session")
        if not session_file.exists():
            raise ConfigError(
                f"فایل سشن کاربر {uid} پیدا نشد ({session_file}).\n"
                f"ابتدا در ترمینال محلی اجرا کنید:\n"
                f"  python login_session.py --user-id {uid}"
            )

        client = TelegramClient(str(session_base), config.api_id, config.api_hash)
        client.flood_sleep_threshold = config.flood_sleep_threshold
        await client.connect()

        if not await client.is_user_authorized():
            await client.disconnect()
            raise ConfigError(
                f"نشست کاربر {uid} منقضی شده یا وارد نشده است.\n"
                f"دوباره در ترمینال محلی اجرا کنید:\n"
                f"  python login_session.py --user-id {uid}"
            )

        me = await client.get_me()
        if me is None or int(me.id) != uid:
            actual_id = getattr(me, "id", None)
            await client.disconnect()
            raise ConfigError(
                f"عدم تطابق هویت فایل سشن {session_file}: انتظار شناسهٔ {uid} بود "
                f"اما حساب متصل‌شده {actual_id} است. برای ایمنی برنامه اجرا نشد."
            )

        user_clients.append(client)
        service = TelegramMembershipService(client, config)
        services_by_uid[uid] = service
        identity = await service.get_account_identity()
        print(f"✅ نشست ایزولهٔ کاربر متصل شد: {identity.format_label()}")

    return user_clients, services_by_uid


async def run_bot(dotenv_path: str = ".env") -> int:
    load_dotenv_file(dotenv_path)
    try:
        config = validate_config(
            os.environ,
            require_bot_token=True,
            require_allowed_users=True,
        )
    except ConfigError as err:
        print(f"❌ {err}")
        return 1

    assert config.bot_token is not None
    sessions_root = Path(config.sessions_dir).resolve()
    sessions_root.mkdir(parents=True, exist_ok=True)
    bot_session_path = sessions_root / config.bot_session_name

    user_clients: list[TelegramClient] = []
    bot_client: TelegramClient | None = None

    try:
        user_clients, services_by_uid = await _connect_isolated_user_clients(config)
        registry = IsolatedAccountRegistry(services_by_uid)
        controller = TelegramBotController(registry)

        bot_client = TelegramClient(
            str(bot_session_path),
            config.api_id,
            config.api_hash,
        )
        bot_client.flood_sleep_threshold = config.flood_sleep_threshold
        await bot_client.start(bot_token=config.bot_token)

        bot_me = await bot_client.get_me()
        bot_username = getattr(bot_me, "username", "(نامشخص)")
        print("=" * 64)
        print(f"🤖 ربات آمادهٔ پاسخ‌گویی است: @{bot_username}")
        print(
            f"👥 کاربران مجاز ({len(config.allowed_user_ids)} نفر): "
            + ", ".join(str(x) for x in config.allowed_user_ids)
        )
        print("ℹ️ یادآوری: ربات فقط تا زمانی پاسخ می‌دهد که این برنامه در حال اجرا باشد.")
        print("ℹ️ برای توقف برنامه، کلیدهای Ctrl+C را بزنید (بستن برنامه نشست‌ها را لغو نمی‌کند).")
        print("=" * 64)

        @bot_client.on(events.NewMessage(incoming=True))
        async def on_new_message(event: events.NewMessage.Event) -> None:
            # Only respond in private chat with the bot.
            if not event.is_private:
                return
            sender = await event.get_sender()
            is_bot_sender = bool(getattr(sender, "bot", False)) or bool(event.out)
            is_forwarded = bool(event.fwd_from)

            response = await controller.handle_message(
                sender_id=event.sender_id,
                text=event.raw_text,
                is_forwarded=is_forwarded,
                is_bot_or_self=is_bot_sender,
            )
            svc = services_by_uid.get(event.sender_id or -1)
            try:
                await _deliver_response(
                    bot_client=bot_client,
                    chat_id=event.chat_id,
                    response=response,
                    service_for_flood=svc,
                )
            except DialogFetchError as err:
                print(f"⚠️ خطای محدودیت در ارسال پاسخ پیام: {err}")

        @bot_client.on(events.CallbackQuery())
        async def on_callback(event: events.CallbackQuery.Event) -> None:
            if not event.is_private:
                await event.answer("استفاده فقط در گفتگوی خصوصی ربات مجاز است.", alert=True)
                return
            sender = await event.get_sender()
            is_bot_sender = bool(getattr(sender, "bot", False))
            raw_data = event.data.decode("utf-8", errors="replace") if event.data else ""

            response = await controller.handle_callback(
                sender_id=event.sender_id,
                data=raw_data,
                is_bot_or_self=is_bot_sender,
            )
            if response.callback_alert:
                await event.answer(response.callback_alert, alert=True)
            else:
                await event.answer()

            svc = services_by_uid.get(event.sender_id or -1)
            try:
                await _deliver_response(
                    bot_client=bot_client,
                    chat_id=event.chat_id,
                    response=response,
                    service_for_flood=svc,
                    edit_event=event if not response.document_name else None,
                )
            except DialogFetchError as err:
                print(f"⚠️ خطای محدودیت در ارسال پاسخ دکمه: {err}")

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        disconnect_task = asyncio.create_task(bot_client.run_until_disconnected())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {disconnect_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        return 0
    except ConfigError as err:
        print(f"❌ {err}")
        return 1
    finally:
        print("\n⏹️ در حال قطع اتصال امن نشست‌ها...")
        if bot_client is not None:
            await bot_client.disconnect()
        for client in user_clients:
            await client.disconnect()
        print("👋 برنامه متوقف شد.")


def main() -> None:
    try:
        sys.exit(asyncio.run(run_bot()))
    except KeyboardInterrupt:
        print("\n👋 برنامه با دستور کاربر متوقف شد.")
        sys.exit(0)


if __name__ == "__main__":
    main()
