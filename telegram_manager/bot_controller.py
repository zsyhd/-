"""Transport-independent inline-button Bot UI controller for membership management."""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import (
    AuthorizationError,
    ConfirmationError,
    DialogFetchError,
    OperationInProgressError,
    SelectionError,
)
from .models import AccountIdentity, DialogItem
from .registry import IsolatedAccountRegistry
from .selection import parse_chat_ids
from .service import (
    TELEGRAM_MAX_MESSAGE_CHARS,
    format_confirmation_preview,
    format_leave_batch_report,
    format_snapshot_file_text,
    format_snapshot_pages,
)

PICKER_PAGE_SIZE = 8
MAX_CALLBACK_DATA_BYTES = 64


@dataclass(frozen=True)
class ButtonSpec:
    """Single Telegram inline keyboard button."""

    label: str
    callback_data: str

    def __post_init__(self) -> None:
        if len(self.callback_data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:
            raise ValueError(
                f"callback_data exceeds Telegram 64-byte limit: {self.callback_data!r}"
            )


@dataclass(frozen=True)
class BotResponse:
    """Normalized output returned by the bot controller for messages or button callbacks."""

    messages: tuple[str, ...]
    buttons: tuple[tuple[ButtonSpec, ...], ...] = ()
    document_name: str | None = None
    document_content: str | None = None
    callback_alert: str | None = None


@dataclass
class _UserUIState:
    """Strictly per-user UI state (never shared across users)."""

    awaiting_leave_ids: bool = False
    selected_ids: list[int] = field(default_factory=list)


def _main_menu_buttons() -> tuple[tuple[ButtonSpec, ...], ...]:
    return (
        (ButtonSpec("📋 فهرست کانال‌ها و گروه‌ها (فقط گزارش)", "menu:list"),),
        (ButtonSpec("📄 دریافت فایل کامل گزارش (.txt)", "menu:file"),),
        (ButtonSpec("🚪 انتخاب موارد برای خروج", "menu:select"),),
        (ButtonSpec("ℹ️ راهنما و حساب فعال", "menu:help"),),
    )


def _truncate_label(text: str, max_len: int = 34) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


def _split_long_text(text: str, limit: int = TELEGRAM_MAX_MESSAGE_CHARS - 100) -> tuple[str, ...]:
    if len(text) <= limit:
        return (text,)
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if current and current_len + line_len > limit:
            chunks.append("\n".join(current))
            current = [line]
            current_len = line_len
        else:
            current.append(line)
            current_len += line_len
    if current:
        chunks.append("\n".join(current))
    return tuple(chunks)


class TelegramBotController:
    """Handles Telegram bot commands and inline buttons with strict user isolation."""

    def __init__(self, registry: IsolatedAccountRegistry) -> None:
        self._registry = registry
        self._ui_state: dict[int, _UserUIState] = {}

    def _state(self, user_id: int) -> _UserUIState:
        state = self._ui_state.get(user_id)
        if state is None:
            state = _UserUIState()
            self._ui_state[user_id] = state
        return state

    async def handle_message(
        self,
        *,
        sender_id: int | None,
        text: str | None,
        is_forwarded: bool = False,
        is_bot_or_self: bool = False,
    ) -> BotResponse:
        try:
            service, account = await self._registry.get_verified_service(
                sender_id=sender_id,
                is_forwarded=is_forwarded,
                is_bot_or_self=is_bot_or_self,
            )
        except AuthorizationError as err:
            return BotResponse(messages=(f"⛔ {err}",))
        except DialogFetchError as err:
            return BotResponse(messages=(f"⚠️ {err}",))

        assert sender_id is not None
        raw = (text or "").strip()
        state = self._state(sender_id)

        if raw in {"/start", "/menu"}:
            state.awaiting_leave_ids = False
            return self._render_home(account)

        if raw == "/help":
            state.awaiting_leave_ids = False
            return self._render_help(account)

        if raw == "/channels":
            state.awaiting_leave_ids = False
            return await self._handle_list_page(sender_id, service, page_index=0, refresh=True)

        if raw == "/cancel":
            state.awaiting_leave_ids = False
            state.selected_ids.clear()
            cancelled = service.cancel_confirmation(sender_id)
            msg = (
                "❌ درخواست خروج در انتظار تأیید لغو شد."
                if cancelled
                else "ℹ️ درخواست خروج فعالی برای لغو وجود نداشت."
            )
            return BotResponse(messages=(msg,), buttons=_main_menu_buttons())

        if raw.startswith("/leave"):
            args = raw[len("/leave") :].strip()
            state.awaiting_leave_ids = False
            if not args:
                return await self._enter_selection_mode(sender_id, service)
            return await self._prepare_preview_from_text(sender_id, service, args)

        if raw.startswith("/confirm"):
            token = raw[len("/confirm") :].strip()
            state.awaiting_leave_ids = False
            if not token:
                return BotResponse(
                    messages=("⚠️ کد تأیید را وارد نکرده‌اید یا از دکمهٔ تأیید استفاده کنید.",),
                    buttons=_main_menu_buttons(),
                )
            return await self._execute_confirm(sender_id, service, token)

        # Only parse IDs as a leave preview if the user explicitly entered selection mode!
        if state.awaiting_leave_ids and raw:
            state.awaiting_leave_ids = False
            return await self._prepare_preview_from_text(sender_id, service, raw)

        # Casual messages or plain numbers NEVER trigger leaving.
        return BotResponse(
            messages=(
                "ℹ️ برای ایمنی حساب، ارسال متن یا عدد معمولی باعث خروج نمی‌شود.\n"
                "از دکمه‌های زیر استفاده کنید:",
            ),
            buttons=_main_menu_buttons(),
        )

    async def handle_callback(
        self,
        *,
        sender_id: int | None,
        data: str | None,
        is_bot_or_self: bool = False,
    ) -> BotResponse:
        try:
            service, account = await self._registry.get_verified_service(
                sender_id=sender_id,
                is_forwarded=False,
                is_bot_or_self=is_bot_or_self,
            )
        except AuthorizationError as err:
            return BotResponse(messages=(f"⛔ {err}",), callback_alert=str(err))
        except DialogFetchError as err:
            return BotResponse(messages=(f"⚠️ {err}",), callback_alert=str(err))

        assert sender_id is not None
        payload = (data or "").strip()
        state = self._state(sender_id)

        if payload == "menu:home":
            state.awaiting_leave_ids = False
            return self._render_home(account)

        if payload == "menu:help":
            state.awaiting_leave_ids = False
            return self._render_help(account)

        if payload == "menu:list":
            state.awaiting_leave_ids = False
            return await self._handle_list_page(sender_id, service, page_index=0, refresh=True)

        if payload.startswith("page:"):
            state.awaiting_leave_ids = False
            page_str = payload.split(":", 1)[1]
            if not page_str.isdigit():
                return BotResponse(messages=("⚠️ شمارهٔ صفحه نامعتبر است.",), buttons=_main_menu_buttons())
            return await self._handle_list_page(
                sender_id, service, page_index=int(page_str), refresh=False
            )

        if payload == "menu:file":
            state.awaiting_leave_ids = False
            return await self._handle_file_export(service)

        if payload == "menu:select":
            return await self._enter_selection_mode(sender_id, service)

        if payload == "menu:cancel_input":
            state.awaiting_leave_ids = False
            state.selected_ids.clear()
            service.cancel_confirmation(sender_id)
            return BotResponse(
                messages=("❌ انتخاب و عملیات خروج لغو شد.",),
                buttons=_main_menu_buttons(),
            )

        if payload.startswith("pick:"):
            sub = payload.split(":", 1)[1]
            if sub == "preview":
                state.awaiting_leave_ids = False
                if not state.selected_ids:
                    return BotResponse(
                        messages=("⚠️ هنوز هیچ موردی انتخاب نشده است.",),
                        callback_alert="هیچ موردی انتخاب نشده است.",
                    )
                return await self._prepare_preview_from_ids(
                    sender_id, service, list(state.selected_ids)
                )
            if sub.isdigit():
                return await self._render_picker_page(sender_id, service, int(sub))

        if payload.startswith("tog:"):
            parts = payload.split(":")
            if len(parts) == 3:
                try:
                    chat_id = int(parts[1])
                    page_idx = int(parts[2])
                except ValueError:
                    return BotResponse(messages=("⚠️ دکمهٔ انتخاب نامعتبر است.",))
                return await self._toggle_picker_item(sender_id, service, chat_id, page_idx)

        if payload.startswith("confirm:"):
            token = payload.split(":", 1)[1]
            state.awaiting_leave_ids = False
            state.selected_ids.clear()
            return await self._execute_confirm(sender_id, service, token)

        if payload.startswith("cancel:"):
            token = payload.split(":", 1)[1]
            state.awaiting_leave_ids = False
            state.selected_ids.clear()
            cancelled = service.cancel_confirmation(sender_id, token=token)
            msg = (
                "❌ عملیات خروج لغو شد و از هیچ موردی خارج نشدید."
                if cancelled
                else "ℹ️ این درخواست قبلاً لغو یا مصرف شده است."
            )
            return BotResponse(messages=(msg,), buttons=_main_menu_buttons())

        return BotResponse(
            messages=("⚠️ دستور انتخاب‌شده ناشناخته است.",),
            buttons=_main_menu_buttons(),
        )

    def _render_home(self, account: AccountIdentity) -> BotResponse:
        text = (
            "مدیریت عضویت کانال‌ها و سوپرگروه‌های تلگرام\n\n"
            f"حساب متصل‌شده: {account.format_label()}\n"
            "• پیش‌فرض برنامه حالت گزارش‌گیری بدون خروج است.\n"
            "• کانال‌ها و گروه‌هایی که مالک یا ادمین هستید به‌صورت پیش‌فرض محافظت می‌شوند.\n"
            "• هیچ خروجی بدون انتخاب صریح و تأیید نهایی یک‌بارمصرف انجام نمی‌شود."
        )
        return BotResponse(messages=(text,), buttons=_main_menu_buttons())

    def _render_help(self, account: AccountIdentity) -> BotResponse:
        text = (
            f"حساب فعال شما: {account.format_label()}\n\n"
            "راهنمای استفاده:\n"
            "1) «فهرست کانال‌ها و گروه‌ها» فهرست تازه (شامل آرشیوشده‌ها) را بدون خروج نمایش می‌دهد.\n"
            "2) «دریافت فایل کامل گزارش» تمام فهرست را در فایل متنی UTF-8 ارسال می‌کند.\n"
            "3) «انتخاب موارد برای خروج» اجازه می‌دهد با دکمه یا ارسال شناسهٔ عددی (مثل -1001234567890) موارد دقیق را انتخاب کنید.\n"
            "4) پیش از خروج، نام و شناسهٔ دقیق موارد نمایش داده می‌شود و باید با دکمهٔ تأیید یک‌بارمصرف (قبل از انقضا) تأیید کنید.\n"
            "5) یادآوری: این ربات فقط تا زمانی پاسخ می‌دهد که برنامه روی دستگاه میزبان در حال اجرا باشد."
        )
        return BotResponse(messages=(text,), buttons=_main_menu_buttons())

    async def _handle_list_page(
        self,
        sender_id: int,
        service,
        *,
        page_index: int,
        refresh: bool,
    ) -> BotResponse:
        try:
            snapshot = (
                await service.fetch_snapshot()
                if refresh or service.latest_snapshot is None
                else service.latest_snapshot
            )
        except DialogFetchError as err:
            return BotResponse(messages=(f"⚠️ {err}",), buttons=_main_menu_buttons())

        pages = format_snapshot_pages(snapshot)
        safe_page = max(0, min(page_index, len(pages) - 1))

        nav_row: list[ButtonSpec] = []
        if safe_page > 0:
            nav_row.append(ButtonSpec("◀️ صفحه قبل", f"page:{safe_page - 1}"))
        if safe_page + 1 < len(pages):
            nav_row.append(ButtonSpec("▶️ صفحه بعد", f"page:{safe_page + 1}"))

        rows: list[tuple[ButtonSpec, ...]] = []
        if nav_row:
            rows.append(tuple(nav_row))
        rows.append(
            (
                ButtonSpec("📄 فایل گزارش (.txt)", "menu:file"),
                ButtonSpec("🔄 بروزرسانی فهرست", "menu:list"),
            )
        )
        rows.append((ButtonSpec("🚪 انتخاب موارد برای خروج", "menu:select"),))
        rows.append((ButtonSpec("🏠 منوی اصلی", "menu:home"),))
        return BotResponse(messages=(pages[safe_page],), buttons=tuple(rows))

    async def _handle_file_export(self, service) -> BotResponse:
        try:
            snapshot = await service.fetch_snapshot()
        except DialogFetchError as err:
            return BotResponse(messages=(f"⚠️ {err}",), buttons=_main_menu_buttons())

        content = format_snapshot_file_text(snapshot)
        caption = (
            f"فایل گزارش کامل عضویت‌های حساب {snapshot.account.format_label()} آماده است "
            "(بدون انجام هیچ خروجی)."
        )
        return BotResponse(
            messages=(caption,),
            buttons=_main_menu_buttons(),
            document_name=f"memberships_{snapshot.account.user_id}.txt",
            document_content=content,
        )

    async def _enter_selection_mode(self, sender_id: int, service) -> BotResponse:
        try:
            snapshot = await service.fetch_snapshot()
        except DialogFetchError as err:
            return BotResponse(messages=(f"⚠️ {err}",), buttons=_main_menu_buttons())

        if not snapshot.items:
            return BotResponse(
                messages=("ℹ️ هیچ کانال یا گروهی در فهرست تازهٔ حساب شما یافت نشد.",),
                buttons=_main_menu_buttons(),
            )

        state = self._state(sender_id)
        state.awaiting_leave_ids = True
        state.selected_ids.clear()
        return await self._render_picker_page(sender_id, service, page_index=0)

    async def _toggle_picker_item(
        self,
        sender_id: int,
        service,
        chat_id: int,
        page_index: int,
    ) -> BotResponse:
        snapshot = service.latest_snapshot
        if snapshot is None:
            return await self._enter_selection_mode(sender_id, service)

        item = snapshot.by_id().get(chat_id)
        if item is None:
            return BotResponse(
                messages=("⚠️ این شناسه در فهرست تازهٔ حساب شما وجود ندارد. فهرست را بروزرسانی کنید.",),
                buttons=_main_menu_buttons(),
            )
        if not item.can_verify_status or item.is_protected_role:
            return BotResponse(
                messages=(
                    f"🛡️ مورد «{item.title}» ({item.role_label}) به‌صورت پیش‌فرض محافظت شده و قابل انتخاب نیست.",
                ),
                callback_alert="موارد مالک/ادمین به‌صورت پیش‌فرض محافظت شده‌اند.",
            )

        state = self._state(sender_id)
        if chat_id in state.selected_ids:
            state.selected_ids.remove(chat_id)
        else:
            state.selected_ids.append(chat_id)
        return await self._render_picker_page(sender_id, service, page_index=page_index)

    async def _render_picker_page(
        self,
        sender_id: int,
        service,
        page_index: int,
    ) -> BotResponse:
        snapshot = service.latest_snapshot
        if snapshot is None:
            return await self._enter_selection_mode(sender_id, service)

        state = self._state(sender_id)
        items: tuple[DialogItem, ...] = snapshot.items
        total_pages = max(1, (len(items) + PICKER_PAGE_SIZE - 1) // PICKER_PAGE_SIZE)
        safe_page = max(0, min(page_index, total_pages - 1))
        start = safe_page * PICKER_PAGE_SIZE
        page_items = items[start : start + PICKER_PAGE_SIZE]

        rows: list[tuple[ButtonSpec, ...]] = []
        for item in page_items:
            if not item.can_verify_status or item.is_protected_role:
                prefix = "🛡️"
            elif item.chat_id in state.selected_ids:
                prefix = "☑️"
            else:
                prefix = "☐"
            arch = " [آرشیو]" if item.archived else ""
            label = f"{prefix} {_truncate_label(item.title + arch)}"
            rows.append((ButtonSpec(label, f"tog:{item.chat_id}:{safe_page}"),))

        nav_row: list[ButtonSpec] = []
        if safe_page > 0:
            nav_row.append(ButtonSpec("◀️ قبلی", f"pick:{safe_page - 1}"))
        if safe_page + 1 < total_pages:
            nav_row.append(ButtonSpec("▶️ بعدی", f"pick:{safe_page + 1}"))
        if nav_row:
            rows.append(tuple(nav_row))

        rows.append(
            (ButtonSpec(f"👁️ پیش‌نمایش خروج ({len(state.selected_ids)} مورد)", "pick:preview"),)
        )
        rows.append((ButtonSpec("❌ انصراف", "menu:cancel_input"),))

        text = (
            f"انتخاب موارد برای خروج — حساب: {snapshot.account.format_label()}\n"
            f"صفحه {safe_page + 1} از {total_pages} | تعداد انتخاب‌شده: {len(state.selected_ids)}\n\n"
            "می‌توانید روی دکمهٔ هر مورد بزنید تا انتخاب شود، یا شناسهٔ عددی دقیق (مثل -1001234567890) را با ویرگول فارسی/انگلیسی بفرستید.\n"
            "موارد دارای علامت 🛡️ (مالک/ادمین/نامشخص) به‌طور پیش‌فرض محافظت می‌شوند."
        )
        return BotResponse(messages=(text,), buttons=tuple(rows))

    async def _prepare_preview_from_text(
        self,
        sender_id: int,
        service,
        raw_text: str,
    ) -> BotResponse:
        try:
            snapshot = await service.fetch_snapshot()
            ids = parse_chat_ids(raw_text, snapshot.by_id().keys())
        except (DialogFetchError, SelectionError) as err:
            return BotResponse(messages=(f"⚠️ {err}",), buttons=_main_menu_buttons())
        return await self._prepare_preview_from_ids(sender_id, service, ids, snapshot=snapshot)

    async def _prepare_preview_from_ids(
        self,
        sender_id: int,
        service,
        target_ids: list[int],
        snapshot=None,
    ) -> BotResponse:
        try:
            fresh = snapshot or await service.fetch_snapshot()
            confirmation = service.create_leave_confirmation(
                requester_id=sender_id,
                target_ids=target_ids,
                fresh_snapshot=fresh,
            )
        except (DialogFetchError, SelectionError) as err:
            return BotResponse(messages=(f"⚠️ {err}",), buttons=_main_menu_buttons())

        preview_text = format_confirmation_preview(confirmation, fresh.account)
        buttons = (
            (ButtonSpec("✅ تأیید نهایی خروج", f"confirm:{confirmation.token}"),),
            (ButtonSpec("❌ لغو عملیات", f"cancel:{confirmation.token}"),),
        )
        return BotResponse(messages=_split_long_text(preview_text), buttons=buttons)

    async def _execute_confirm(
        self,
        sender_id: int,
        service,
        token: str,
    ) -> BotResponse:
        try:
            result = await service.execute_confirmed_leave(
                requester_id=sender_id,
                token=token,
            )
        except (ConfirmationError, OperationInProgressError, DialogFetchError) as err:
            return BotResponse(
                messages=(f"⚠️ {err}",),
                buttons=_main_menu_buttons(),
                callback_alert=str(err)[:180],
            )

        report_text = format_leave_batch_report(result)
        return BotResponse(
            messages=_split_long_text(report_text),
            buttons=_main_menu_buttons(),
        )
