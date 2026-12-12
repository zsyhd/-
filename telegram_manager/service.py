"""Core membership inspection, confirmation, access control, and safe leave service."""

from __future__ import annotations

import asyncio
import random
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Protocol, TypeVar

from .config import AppConfig
from .errors import (
    AuthorizationError,
    ConfirmationError,
    DialogFetchError,
    OperationInProgressError,
    SelectionError,
    TelegramFloodWaitError,
    TelegramUserNotParticipantError,
)
from .models import (
    AccountIdentity,
    ChatKind,
    DialogItem,
    DialogSnapshot,
    LeaveBatchResult,
    LeaveItemResult,
    LeaveStatus,
    PendingConfirmation,
)

T = TypeVar("T")

TELEGRAM_MAX_MESSAGE_CHARS = 4096
SAFE_PAGE_CHARS = 3700


class TelegramUserClientProtocol(Protocol):
    """Minimal async interface matching Telethon v1 TelegramClient."""

    flood_sleep_threshold: int

    async def get_me(self) -> Any: ...

    def iter_dialogs(self, *, ignore_migrated: bool = False) -> Any: ...

    async def delete_dialog(self, entity: Any) -> Any: ...


class AuthorizationGuard:
    """Controls who can trigger actions and blocks forwarded/self-generated loops."""

    def __init__(self, allowed_user_ids: set[int] | None) -> None:
        self._allowed_user_ids = set(allowed_user_ids) if allowed_user_ids is not None else None

    def verify_request(
        self,
        *,
        sender_id: int | None,
        is_forwarded: bool = False,
        is_bot_or_self: bool = False,
    ) -> None:
        if is_bot_or_self:
            raise AuthorizationError("پیام‌های تولیدشده توسط ربات یا خود برنامه اجرا نمی‌شوند.")
        if is_forwarded:
            raise AuthorizationError("فرمان‌های فورواردشده برای جلوگیری از اجرای ناخواسته پذیرفته نمی‌شوند.")
        if sender_id is None or sender_id <= 0:
            raise AuthorizationError("هویت فرستنده قابل تأیید نیست.")
        if self._allowed_user_ids is not None and sender_id not in self._allowed_user_ids:
            raise AuthorizationError("شما مجوز استفاده از این ربات را ندارید.")


def is_dialog_muted(dialog: Any, now: datetime | None = None) -> bool:
    """Safely inspect Telegram notify_settings mute status."""
    inner = getattr(dialog, "dialog", None)
    ns = getattr(inner, "notify_settings", None)
    if not ns:
        return False
    if getattr(ns, "silent", False):
        return True
    mute_until = getattr(ns, "mute_until", None)
    if not mute_until:
        return False
    ref_now = now or datetime.now(timezone.utc)
    if isinstance(mute_until, int):
        return mute_until > int(ref_now.timestamp())
    if isinstance(mute_until, datetime):
        if mute_until.tzinfo is None:
            mute_until = mute_until.replace(tzinfo=timezone.utc)
        return mute_until > ref_now
    return False


def build_dialog_item(dialog: Any, now: datetime | None = None) -> DialogItem | None:
    """Convert a Telethon dialog into a normalized DialogItem, skipping private chats."""
    is_channel = bool(getattr(dialog, "is_channel", False))
    is_group = bool(getattr(dialog, "is_group", False))
    if not (is_channel or is_group):
        return None

    entity = getattr(dialog, "entity", None)
    can_verify = entity is not None and (
        hasattr(entity, "creator") or hasattr(entity, "admin_rights")
    )
    is_megagroup = bool(getattr(entity, "megagroup", False)) if entity is not None else False
    is_creator = bool(getattr(entity, "creator", False)) if entity is not None else False
    is_admin = bool(getattr(entity, "admin_rights", None)) if entity is not None else False
    username = getattr(entity, "username", None) if entity is not None else None

    if is_channel and not is_megagroup:
        kind = ChatKind.CHANNEL
    elif is_channel and is_megagroup:
        kind = ChatKind.SUPERGROUP
    else:
        kind = ChatKind.BASIC_GROUP

    title = (getattr(dialog, "title", None) or getattr(dialog, "name", None) or "(بدون نام)").strip()
    chat_id = int(getattr(dialog, "id"))
    archived = bool(getattr(dialog, "archived", False))
    input_entity = getattr(dialog, "input_entity", entity)

    return DialogItem(
        chat_id=chat_id,
        title=title or "(بدون نام)",
        kind=kind,
        archived=archived,
        muted=is_dialog_muted(dialog, now=now),
        is_creator=is_creator,
        is_admin=is_admin,
        can_verify_status=can_verify,
        username=username,
        input_entity=input_entity,
    )


class TelegramMembershipService:
    """Coordinates read-only inspection, one-time confirmations, and guarded leaves."""

    def __init__(
        self,
        user_client: TelegramUserClientProtocol,
        config: AppConfig,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        clock_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = user_client
        self._config = config
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._clock = clock_fn or (lambda: datetime.now(timezone.utc))
        self._leave_lock = asyncio.Lock()
        self._pending_by_requester: dict[int, PendingConfirmation] = {}
        self._latest_snapshot: DialogSnapshot | None = None

        # Enforce explicit FloodWait handling on every Telethon request path.
        if hasattr(self._client, "flood_sleep_threshold"):
            self._client.flood_sleep_threshold = self._config.flood_sleep_threshold

    @property
    def is_leave_running(self) -> bool:
        return self._leave_lock.locked()

    @property
    def latest_snapshot(self) -> DialogSnapshot | None:
        return self._latest_snapshot

    async def get_account_identity(self) -> AccountIdentity:
        """Fetch active account identity so the user always sees which account is connected."""
        try:
            me = await self._client.get_me()
        except TelegramFloodWaitError as err:
            raise DialogFetchError(
                f"تلگرام برای بررسی هویت حساب محدودیت {err.seconds} ثانیه‌ای اعمال کرده است.",
                wait_seconds=err.seconds,
            ) from err
        if me is None or getattr(me, "id", None) is None:
            raise DialogFetchError("هویت حساب فعال تلگرام قابل دریافت نبود.")
        return AccountIdentity(
            user_id=int(me.id),
            first_name=str(getattr(me, "first_name", "") or ""),
            last_name=str(getattr(me, "last_name", "") or ""),
            username=getattr(me, "username", None),
        )

    async def fetch_snapshot(self) -> DialogSnapshot:
        """Fetch all channels, supergroups, and basic groups (including archived, excluding migrated)."""
        account = await self.get_account_identity()
        now = self._clock()
        items: list[DialogItem] = []

        try:
            async for dialog in self._client.iter_dialogs(ignore_migrated=True):
                normalized = build_dialog_item(dialog, now=now)
                if normalized is not None:
                    items.append(normalized)
        except TelegramFloodWaitError as err:
            raise DialogFetchError(
                f"دریافت فهرست به دلیل محدودیت تلگرام متوقف شد (زمان انتظار اعلام‌شده: {err.seconds} ثانیه). "
                "لطفاً پس از پایان این زمان دوباره تلاش کنید.",
                wait_seconds=err.seconds,
            ) from err

        # Sort archived first for visibility, then by chat kind and title.
        kind_order = {
            ChatKind.CHANNEL: 0,
            ChatKind.SUPERGROUP: 1,
            ChatKind.BASIC_GROUP: 2,
        }
        items.sort(key=lambda x: (not x.archived, kind_order[x.kind], x.title.lower(), x.chat_id))
        snapshot = DialogSnapshot(account=account, items=tuple(items), fetched_at=now)
        self._latest_snapshot = snapshot
        return snapshot

    def create_leave_confirmation(
        self,
        *,
        requester_id: int,
        target_ids: list[int],
        fresh_snapshot: DialogSnapshot,
    ) -> PendingConfirmation:
        """Create a one-time, expiring confirmation preview for explicitly selected IDs."""
        if not target_ids:
            raise SelectionError("هیچ موردی برای خروج انتخاب نشده است.")

        by_id = fresh_snapshot.by_id()
        missing = [cid for cid in target_ids if cid not in by_id]
        if missing:
            raise SelectionError(
                "شناسه‌های زیر در فهرست تازهٔ این حساب وجود ندارند: "
                + "، ".join(str(x) for x in missing[:5])
            )

        eligible: list[DialogItem] = []
        protected_preview: list[tuple[DialogItem, str]] = []
        seen: set[int] = set()

        for cid in target_ids:
            if cid in seen:
                continue
            seen.add(cid)
            item = by_id[cid]
            if not item.can_verify_status:
                protected_preview.append(
                    (item, "وضعیت مالک/ادمین قابل تأیید نیست (محافظت پیش‌فرض)")
                )
            elif item.is_creator:
                protected_preview.append((item, "شما مالک این مورد هستید (محافظت پیش‌فرض)"))
            elif item.is_admin:
                protected_preview.append((item, "شما ادمین این مورد هستید (محافظت پیش‌فرض)"))
            else:
                eligible.append(item)

        if not eligible:
            reasons = "؛ ".join(f"{it.title} ({reason})" for it, reason in protected_preview[:5])
            raise SelectionError(
                "هیچ مورد مجازی برای خروج باقی نماند. موارد محافظت‌شده: " + reasons
            )

        truncated_count = 0
        if len(eligible) > self._config.max_leaves_per_run:
            truncated_count = len(eligible) - self._config.max_leaves_per_run
            eligible = eligible[: self._config.max_leaves_per_run]

        now = self._clock()
        token = secrets.token_urlsafe(6)
        confirmation = PendingConfirmation(
            token=token,
            requester_id=requester_id,
            account_id=fresh_snapshot.account.user_id,
            selected_targets=tuple(eligible),
            protected_preview=tuple(protected_preview),
            truncated_count=truncated_count,
            created_at=now,
            expires_at=now + timedelta(seconds=self._config.confirmation_ttl_sec),
        )
        self._pending_by_requester[requester_id] = confirmation
        return confirmation

    def get_pending_confirmation(self, requester_id: int) -> PendingConfirmation | None:
        return self._pending_by_requester.get(requester_id)

    def cancel_confirmation(self, requester_id: int, token: str | None = None) -> bool:
        """Cancel an active pending confirmation for the requester."""
        pending = self._pending_by_requester.get(requester_id)
        if pending is None or pending.used or pending.cancelled:
            return False
        if token is not None and pending.token != token:
            return False
        pending.cancelled = True
        return True

    async def execute_confirmed_leave(
        self,
        *,
        requester_id: int,
        token: str,
    ) -> LeaveBatchResult:
        """Execute a previously previewed leave batch after strict re-verification."""
        if self._leave_lock.locked():
            raise OperationInProgressError(
                "یک عملیات خروج دیگر در حال اجراست. تا پایان آن عملیات جدیدی شروع نمی‌شود."
            )

        pending = self._pending_by_requester.get(requester_id)
        if pending is None or pending.token != token:
            raise ConfirmationError("کد تأیید نامعتبر است یا درخواست خروجی ثبت نشده است.")
        if pending.cancelled:
            raise ConfirmationError("این درخواست خروج قبلاً لغو شده است.")
        if pending.used:
            raise ConfirmationError("این کد تأیید یک‌بارمصرف قبلاً استفاده شده است.")
        if pending.is_expired(self._clock()):
            raise ConfirmationError(
                "مهلت تأیید این درخواست تمام شده است. برای خروج، فهرست را تازه کرده و دوباره انتخاب کنید."
            )

        async with self._leave_lock:
            # Re-check inside lock and mark consumed atomically so duplicate clicks cannot replay.
            if pending.used or pending.cancelled:
                raise ConfirmationError("این کد تأیید دیگر معتبر نیست.")
            if pending.is_expired(self._clock()):
                raise ConfirmationError("مهلت تأیید به پایان رسیده است.")
            pending.used = True

            started_at = self._clock()
            refreshed = await self.fetch_snapshot()
            if refreshed.account.user_id != pending.account_id:
                raise ConfirmationError(
                    "حساب فعال تلگرام تغییر کرده است؛ برای امنیت، عملیات خروج متوقف شد."
                )

            refreshed_by_id = refreshed.by_id()
            results: list[LeaveItemResult] = []
            targets = list(pending.selected_targets)
            stopped_early = False
            stop_reason = ""

            for idx, preview_item in enumerate(targets):
                fresh_item = refreshed_by_id.get(preview_item.chat_id)
                if fresh_item is None:
                    results.append(
                        LeaveItemResult(
                            chat_id=preview_item.chat_id,
                            title=preview_item.title,
                            kind=preview_item.kind,
                            status=LeaveStatus.ALREADY_LEFT,
                            reason="در بررسی تازه در فهرست عضویت‌های حساب وجود نداشت.",
                        )
                    )
                    continue

                if not fresh_item.can_verify_status:
                    results.append(
                        LeaveItemResult(
                            chat_id=fresh_item.chat_id,
                            title=fresh_item.title,
                            kind=fresh_item.kind,
                            status=LeaveStatus.SKIPPED,
                            reason="امکان تأیید وضعیت عضویت یا مالک/ادمین‌بودن وجود نداشت.",
                        )
                    )
                    continue

                if fresh_item.is_creator or fresh_item.is_admin:
                    role = "مالک" if fresh_item.is_creator else "ادمین"
                    results.append(
                        LeaveItemResult(
                            chat_id=fresh_item.chat_id,
                            title=fresh_item.title,
                            kind=fresh_item.kind,
                            status=LeaveStatus.SKIPPED,
                            reason=f"در بررسی دوباره مشخص شد شما {role} هستید (محافظت پیش‌فرض).",
                        )
                    )
                    continue

                outcome, halt_reason = await self._leave_single_with_flood_policy(fresh_item)
                results.append(outcome)

                if halt_reason is not None:
                    stopped_early = True
                    stop_reason = halt_reason
                    # Mark all remaining items explicitly as unprocessed.
                    for remaining in targets[idx + 1 :]:
                        results.append(
                            LeaveItemResult(
                                chat_id=remaining.chat_id,
                                title=remaining.title,
                                kind=remaining.kind,
                                status=LeaveStatus.UNPROCESSED,
                                reason="به دلیل توقف عملیات پس از محدودیت تلگرام پردازش نشد.",
                            )
                        )
                    break

                # Polite pacing between requests (not a guarantee against Telegram limits).
                if idx + 1 < len(targets):
                    processed_count = idx + 1
                    if processed_count % self._config.batch_size == 0:
                        pause = self._jitter(
                            self._config.batch_pause_min_sec,
                            self._config.batch_pause_max_sec,
                        )
                    else:
                        pause = self._jitter(
                            self._config.min_delay_sec,
                            self._config.max_delay_sec,
                        )
                    if pause > 0:
                        await self._sleep(pause)

            return LeaveBatchResult(
                account=refreshed.account,
                results=tuple(results),
                stopped_early=stopped_early,
                stop_reason=stop_reason,
                started_at=started_at,
                finished_at=self._clock(),
            )

    async def _leave_single_with_flood_policy(
        self, item: DialogItem
    ) -> tuple[LeaveItemResult, str | None]:
        """Leave one chat with strict FloodWait handling on both initial attempt and retry."""
        try:
            await self._client.delete_dialog(item.input_entity)
            return (
                LeaveItemResult(
                    chat_id=item.chat_id,
                    title=item.title,
                    kind=item.kind,
                    status=LeaveStatus.LEFT,
                ),
                None,
            )
        except TelegramUserNotParticipantError:
            return (
                LeaveItemResult(
                    chat_id=item.chat_id,
                    title=item.title,
                    kind=item.kind,
                    status=LeaveStatus.ALREADY_LEFT,
                    reason="کاربر پیش‌تر از این مورد خارج شده بود.",
                ),
                None,
            )
        except TelegramFloodWaitError as first_err:
            if first_err.seconds > self._config.max_flood_wait_sec:
                reason = (
                    f"محدودیت طولانی تلگرام ({first_err.seconds} ثانیه، بیشتر از سقف "
                    f"{self._config.max_flood_wait_sec} ثانیه). عملیات متوقف شد."
                )
                return (
                    LeaveItemResult(
                        chat_id=item.chat_id,
                        title=item.title,
                        kind=item.kind,
                        status=LeaveStatus.UNPROCESSED,
                        reason=reason,
                    ),
                    reason,
                )

            wait_sec = first_err.seconds + self._jitter(5.0, 12.0)
            await self._sleep(wait_sec)

            # Retry once, with explicit FloodWaitError handling BEFORE generic Exception!
            try:
                await self._client.delete_dialog(item.input_entity)
                return (
                    LeaveItemResult(
                        chat_id=item.chat_id,
                        title=item.title,
                        kind=item.kind,
                        status=LeaveStatus.LEFT,
                        reason=f"پس از انتظار {first_err.seconds} ثانیه‌ای انجام شد.",
                    ),
                    None,
                )
            except TelegramFloodWaitError as retry_err:
                reason = (
                    f"محدودیت مجدد تلگرام در تلاش دوم ({retry_err.seconds} ثانیه). "
                    "برای جلوگیری از تکرار بی‌محابای درخواست‌ها، عملیات بلافاصله متوقف شد."
                )
                return (
                    LeaveItemResult(
                        chat_id=item.chat_id,
                        title=item.title,
                        kind=item.kind,
                        status=LeaveStatus.UNPROCESSED,
                        reason=reason,
                    ),
                    reason,
                )
            except TelegramUserNotParticipantError:
                return (
                    LeaveItemResult(
                        chat_id=item.chat_id,
                        title=item.title,
                        kind=item.kind,
                        status=LeaveStatus.ALREADY_LEFT,
                        reason="کاربر پیش‌تر از این مورد خارج شده بود.",
                    ),
                    None,
                )
            except Exception as retry_exc:
                return (
                    LeaveItemResult(
                        chat_id=item.chat_id,
                        title=item.title,
                        kind=item.kind,
                        status=LeaveStatus.FAILED,
                        reason=f"خطا در تلاش مجدد: {type(retry_exc).__name__}",
                    ),
                    None,
                )
        except Exception as exc:
            return (
                LeaveItemResult(
                    chat_id=item.chat_id,
                    title=item.title,
                    kind=item.kind,
                    status=LeaveStatus.FAILED,
                    reason=f"خطا در خروج: {type(exc).__name__}",
                ),
                None,
            )

    async def send_with_flood_control(
        self,
        send_call: Callable[[], Awaitable[T]],
        *,
        max_wait_sec: int = 30,
    ) -> T:
        """Guard outbound report/bot message sends against FloodWaitError."""
        try:
            return await send_call()
        except TelegramFloodWaitError as err:
            if err.seconds > max_wait_sec:
                raise DialogFetchError(
                    f"ارسال پیام به دلیل محدودیت تلگرام ({err.seconds} ثانیه) انجام نشد.",
                    wait_seconds=err.seconds,
                ) from err
            await self._sleep(err.seconds + 1.0)
            try:
                return await send_call()
            except TelegramFloodWaitError as retry_err:
                raise DialogFetchError(
                    f"ارسال پیام در تلاش دوم نیز با محدودیت {retry_err.seconds} ثانیه‌ای مواجه شد.",
                    wait_seconds=retry_err.seconds,
                ) from retry_err


def format_snapshot_header(snapshot: DialogSnapshot) -> str:
    """Build a clear Persian summary header separating channels, supergroups, and basic groups."""
    lines = [
        f"حساب فعال: {snapshot.account.format_label()}",
        f"کانال‌ها: {snapshot.channels_count} | سوپرگروه‌ها: {snapshot.supergroups_count} "
        f"(جمع کانال و سوپرگروه: {snapshot.channels_and_supergroups_count})",
        f"گروه‌های عادی (جدا از سهمیهٔ کانال/سوپرگروه): {snapshot.basic_groups_count}",
        f"موارد آرشیوشده: {snapshot.archived_count}",
        "توجه: آرشیوشدن به معنای عضویت ناخواسته یا مخرب نیست و این فهرست فقط موارد بازگشتی از Telegram API را نشان می‌دهد.",
    ]
    return "\n".join(lines)


def format_dialog_line(index: int, item: DialogItem) -> str:
    flags: list[str] = []
    if item.archived:
        flags.append("آرشیو")
    if item.muted:
        flags.append("میوت")
    if not item.can_verify_status:
        flags.append("وضعیت نامشخص/محافظت‌شده")
    elif item.is_creator:
        flags.append("مالک")
    elif item.is_admin:
        flags.append("ادمین")
    flag_text = "، ".join(flags) if flags else "عادی"
    return (
        f"{index}. [{item.kind.value}] {item.title}\n"
        f"   ID: {item.chat_id} | وضعیت: {flag_text} | لینک: {item.link}"
    )


def format_snapshot_pages(
    snapshot: DialogSnapshot,
    *,
    max_chars: int = SAFE_PAGE_CHARS,
) -> list[str]:
    """Paginate the dialog list safely within Telegram's 4096-character message limit."""
    limit = min(max_chars, TELEGRAM_MAX_MESSAGE_CHARS - 100)
    header = format_snapshot_header(snapshot)
    if not snapshot.items:
        return [header + "\n\nهیچ کانال یا گروهی در فهرست بازگشتی حساب یافت نشد."]

    pages: list[str] = []
    current_lines: list[str] = [header, ""]
    current_len = len(header) + 1

    for idx, item in enumerate(snapshot.items, 1):
        entry = format_dialog_line(idx, item)
        entry_len = len(entry) + 1
        if current_len + entry_len > limit and len(current_lines) > 2:
            pages.append("\n".join(current_lines))
            current_lines = [entry]
            current_len = entry_len
        else:
            current_lines.append(entry)
            current_len += entry_len

    if current_lines:
        pages.append("\n".join(current_lines))

    total = len(pages)
    if total > 1:
        pages = [f"صفحه {i} از {total}\n\n{page}" for i, page in enumerate(pages, 1)]
    return pages


def format_snapshot_file_text(snapshot: DialogSnapshot) -> str:
    """Create a complete UTF-8 report suitable for file export."""
    lines = [format_snapshot_header(snapshot), "=" * 60]
    for idx, item in enumerate(snapshot.items, 1):
        lines.append(format_dialog_line(idx, item))
    return "\n".join(lines) + "\n"


def format_confirmation_preview(
    confirmation: PendingConfirmation,
    account: AccountIdentity,
) -> str:
    """Build a clear confirmation prompt with exact titles, IDs, expiry, and protected items."""
    ttl_seconds = max(0, int((confirmation.expires_at - confirmation.created_at).total_seconds()))
    lines = [
        f"پیش‌نمایش خروج برای حساب: {account.format_label()}",
        f"تعداد موارد آمادهٔ خروج: {len(confirmation.selected_targets)}",
        "",
    ]
    for idx, item in enumerate(confirmation.selected_targets, 1):
        arch = " [آرشیو]" if item.archived else ""
        lines.append(f"{idx}. {item.title}{arch} ({item.kind.value}) | ID: {item.chat_id}")

    if confirmation.protected_preview:
        lines.append("")
        lines.append("موارد محافظت‌شده (در این عملیات خارج نمی‌شوند):")
        for item, reason in confirmation.protected_preview:
            lines.append(f"- {item.title} | ID: {item.chat_id} ({reason})")

    if confirmation.truncated_count > 0:
        lines.append("")
        lines.append(
            f"توجه: {confirmation.truncated_count} مورد دیگر به دلیل سقف تعداد خروج در هر اجرا "
            "در این نوبت قرار نگرفته‌اند."
        )

    lines.extend(
        [
            "",
            f"کد تأیید یک‌بارمصرف: {confirmation.token} (مهلت اعتبار: {ttl_seconds} ثانیه)",
            "برای ادامه، تأیید نهایی را بزنید؛ در غیر این صورت عملیات را لغو کنید.",
        ]
    )
    return "\n".join(lines)


def format_leave_batch_report(batch: LeaveBatchResult) -> str:
    """Format a structured Persian report distinguishing left, skipped, failed, and unprocessed."""
    left_count = batch.count_by_status(LeaveStatus.LEFT)
    already_count = batch.count_by_status(LeaveStatus.ALREADY_LEFT)
    skipped_count = batch.count_by_status(LeaveStatus.SKIPPED)
    failed_count = batch.count_by_status(LeaveStatus.FAILED)
    unprocessed_count = batch.count_by_status(LeaveStatus.UNPROCESSED)

    lines = [
        f"گزارش نتیجهٔ عملیات خروج — حساب: {batch.account.format_label()}",
        f"خارج‌شده: {left_count} | قبلاً خارج شده بودید: {already_count} | "
        f"ردشده: {skipped_count} | خطا: {failed_count} | پردازش‌نشده: {unprocessed_count}",
    ]
    if batch.stopped_early and batch.stop_reason:
        lines.append(f"توقف زودهنگام: {batch.stop_reason}")

    lines.append("")
    for item in batch.results:
        suffix = f" — {item.reason}" if item.reason else ""
        lines.append(
            f"- [{item.status.value}] {item.title} ({item.kind.value}) | ID: {item.chat_id}{suffix}"
        )
    return "\n".join(lines)
