"""Per-user isolated session registry ensuring strict account separation."""

from __future__ import annotations

from pathlib import Path

from .errors import AuthorizationError
from .models import AccountIdentity
from .service import AuthorizationGuard, TelegramMembershipService


def safe_user_session_path(base_dir: str | Path, telegram_user_id: int) -> Path:
    """Resolve an isolated Telethon session file path strictly inside base_dir."""
    if telegram_user_id <= 0:
        raise ValueError("شناسهٔ عددی کاربر تلگرام باید عدد صحیح مثبت باشد.")
    root = Path(base_dir).resolve()
    candidate = (root / f"user_{telegram_user_id}").resolve()
    if candidate.parent != root:
        raise ValueError("مسیر فایل سشن خارج از پوشهٔ مجاز است.")
    return candidate


class IsolatedAccountRegistry:
    """Maps each authorized Telegram user ID to its own dedicated account service.

    Guarantees:
    - A command from user A can never resolve or touch user B's service or session.
    - Before serving requests, the underlying Telethon session identity is verified
      against the registered user ID so a swapped/misconfigured session is blocked.
    """

    def __init__(self, services_by_user_id: dict[int, TelegramMembershipService]) -> None:
        if not services_by_user_id:
            raise ValueError("حداقل یک کاربر مجاز باید در رجیستری ثبت شود.")
        for uid in services_by_user_id:
            if not isinstance(uid, int) or uid <= 0:
                raise ValueError(f"شناسهٔ کاربری نامعتبر است: {uid!r}")
        self._services: dict[int, TelegramMembershipService] = dict(services_by_user_id)
        self._guard = AuthorizationGuard(set(self._services.keys()))

    @property
    def allowed_user_ids(self) -> frozenset[int]:
        return frozenset(self._services.keys())

    def authorize_event(
        self,
        *,
        sender_id: int | None,
        is_forwarded: bool = False,
        is_bot_or_self: bool = False,
    ) -> int:
        self._guard.verify_request(
            sender_id=sender_id,
            is_forwarded=is_forwarded,
            is_bot_or_self=is_bot_or_self,
        )
        assert sender_id is not None
        return sender_id

    def get_service(self, user_id: int) -> TelegramMembershipService:
        service = self._services.get(user_id)
        if service is None:
            raise AuthorizationError("شما مجوز دسترسی به این ربات را ندارید.")
        return service

    async def get_verified_service(
        self,
        *,
        sender_id: int | None,
        is_forwarded: bool = False,
        is_bot_or_self: bool = False,
    ) -> tuple[TelegramMembershipService, AccountIdentity]:
        """Authorize caller and verify the bound Telethon session belongs to that exact user."""
        uid = self.authorize_event(
            sender_id=sender_id,
            is_forwarded=is_forwarded,
            is_bot_or_self=is_bot_or_self,
        )
        service = self.get_service(uid)
        identity = await service.get_account_identity()
        if identity.user_id != uid:
            raise AuthorizationError(
                "عدم تطابق هویت نشست با کاربر درخواست‌کننده: "
                "نشست متصل‌شده متعلق به حساب دیگری است و برای جلوگیری از دسترسی غیرمجاز مسدود شد."
            )
        return service, identity
