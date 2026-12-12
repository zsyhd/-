"""Environment loading and strict configuration validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .errors import ConfigError

_PLACEHOLDER_API_IDS = {123456, 1234567, 12345678}
_PLACEHOLDER_STRINGS = {
    "",
    "your_api_hash",
    "your_bot_token",
    "replace_me",
    "changeme",
    "example",
    "my_api_hash",
    "my_bot_token",
}
_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_BOT_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{20,}$")
_PERSIAN_TO_ASCII = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩،؛", "01234567890123456789,,")


def load_dotenv_file(dotenv_path: str | Path = ".env") -> dict[str, str]:
    """Read key=value pairs from a local .env file without overwriting existing env vars."""
    path = Path(dotenv_path)
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        loaded[key] = value
        os.environ.setdefault(key, value)
    return loaded


@dataclass(frozen=True)
class AppConfig:
    """Validated runtime settings. Secrets are excluded from repr()."""

    api_id: int
    api_hash: str
    bot_token: str | None = None
    owner_id: int | None = None
    allowed_user_ids: tuple[int, ...] = ()
    sessions_dir: str = "sessions"
    session_name: str = "telegram_user_session"
    bot_session_name: str = "telegram_bot_session"
    min_delay_sec: float = 4.0
    max_delay_sec: float = 8.0
    batch_size: int = 10
    batch_pause_min_sec: float = 20.0
    batch_pause_max_sec: float = 35.0
    max_leaves_per_run: int = 30
    max_flood_wait_sec: int = 120
    confirmation_ttl_sec: int = 120
    flood_sleep_threshold: int = 0

    def __repr__(self) -> str:
        return (
            "AppConfig("
            f"api_id={self.api_id}, "
            "api_hash='***REDACTED***', "
            f"bot_token={'***REDACTED***' if self.bot_token else None}, "
            f"allowed_user_ids={self.allowed_user_ids}, "
            f"sessions_dir={self.sessions_dir!r}, "
            f"max_leaves_per_run={self.max_leaves_per_run}, "
            f"max_flood_wait_sec={self.max_flood_wait_sec}, "
            f"flood_sleep_threshold={self.flood_sleep_threshold})"
        )


def _parse_int(env: Mapping[str, str], key: str, default: int | None = None) -> int | None:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip().translate(_PERSIAN_TO_ASCII))
    except ValueError as exc:
        raise ConfigError(f"مقدار متغیر {key} باید یک عدد صحیح معتبر باشد.") from exc


def _parse_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip().translate(_PERSIAN_TO_ASCII))
    except ValueError as exc:
        raise ConfigError(f"مقدار متغیر {key} باید یک عدد معتبر باشد.") from exc


def parse_allowed_user_ids(raw: str) -> tuple[int, ...]:
    """Parse comma-separated numeric Telegram user IDs strictly."""
    normalized = raw.translate(_PERSIAN_TO_ASCII).strip()
    if not normalized:
        return ()
    ids: list[int] = []
    seen: set[int] = set()
    for part in normalized.split(","):
        token = part.strip()
        if not token:
            continue
        if not token.isdigit():
            raise ConfigError(
                f"شناسهٔ کاربری «{token}» در TG_ALLOWED_USER_IDS نامعتبر است (فقط عدد مثبت مجاز است)."
            )
        uid = int(token)
        if uid <= 0:
            raise ConfigError("شناسه‌های کاربری در TG_ALLOWED_USER_IDS باید مثبت باشند.")
        if uid not in seen:
            ids.append(uid)
            seen.add(uid)
    return tuple(ids)


def validate_config(
    env: Mapping[str, str],
    *,
    require_bot_token: bool = True,
    require_owner_id: bool = False,
    require_allowed_users: bool = False,
) -> AppConfig:
    """Validate environment configuration and fail with actionable Persian errors."""
    errors: list[str] = []

    raw_api_id = (env.get("TG_API_ID") or "").strip().translate(_PERSIAN_TO_ASCII)
    api_id: int | None = None
    if not raw_api_id:
        errors.append("متغیر TG_API_ID تنظیم نشده است (از my.telegram.org دریافت کنید).")
    else:
        try:
            api_id = int(raw_api_id)
            if api_id <= 0 or api_id in _PLACEHOLDER_API_IDS:
                errors.append(
                    "مقدار TG_API_ID نامعتبر یا مقدار نمونه (مثل 123456) است؛ شناسهٔ واقعی خود را وارد کنید."
                )
        except ValueError:
            errors.append("مقدار TG_API_ID باید فقط شامل رقم باشد.")

    api_hash = (env.get("TG_API_HASH") or "").strip()
    if not api_hash or api_hash.lower() in _PLACEHOLDER_STRINGS:
        errors.append(
            "متغیر TG_API_HASH تنظیم نشده یا هنوز مقدار نمونه است (از my.telegram.org دریافت کنید)."
        )
    elif not _HEX_32_RE.match(api_hash):
        errors.append(
            "قالب TG_API_HASH معتبر نیست (مقدار واقعی معمولاً ۳۲ کاراکتر هگزادسیمال است)."
        )

    bot_token_raw = (env.get("TG_BOT_TOKEN") or "").strip()
    bot_token: str | None = bot_token_raw or None
    if require_bot_token:
        if not bot_token or bot_token.lower() in _PLACEHOLDER_STRINGS:
            errors.append(
                "متغیر TG_BOT_TOKEN تنظیم نشده است (توکن جدید را از @BotFather گرفته و فقط در فایل .env محلی قرار دهید)."
            )
        elif not _BOT_TOKEN_RE.match(bot_token):
            errors.append("قالب TG_BOT_TOKEN معتبر نیست.")

    owner_id: int | None = None
    raw_owner = (env.get("TG_OWNER_ID") or "").strip().translate(_PERSIAN_TO_ASCII)
    if raw_owner:
        try:
            owner_id = int(raw_owner)
            if owner_id <= 0:
                errors.append("متغیر TG_OWNER_ID باید شناسهٔ عددی مثبت حساب تلگرام شما باشد.")
        except ValueError:
            errors.append("متغیر TG_OWNER_ID باید فقط شامل عدد باشد.")
    elif require_owner_id:
        errors.append(
            "متغیر TG_OWNER_ID تنظیم نشده است؛ برای محدودکردن دسترسی ربات به حساب خودتان ضروری است."
        )

    allowed_user_ids: tuple[int, ...] = ()
    raw_allowed = (env.get("TG_ALLOWED_USER_IDS") or "").strip()
    if raw_allowed:
        try:
            allowed_user_ids = parse_allowed_user_ids(raw_allowed)
        except ConfigError as exc:
            errors.append(str(exc))
    elif owner_id is not None:
        allowed_user_ids = (owner_id,)

    if require_allowed_users and not allowed_user_ids:
        errors.append(
            "متغیر TG_ALLOWED_USER_IDS (شناسهٔ عددی کاربران مجاز، مثل 111111111,222222222) تنظیم نشده است."
        )

    sessions_dir = (env.get("TG_SESSIONS_DIR") or "sessions").strip()
    if not sessions_dir:
        errors.append("مسیر پوشهٔ نشست‌ها (TG_SESSIONS_DIR) نباید خالی باشد.")

    session_name = (env.get("TG_SESSION_NAME") or "telegram_user_session").strip()
    if not session_name:
        errors.append("نام فایل سشن (TG_SESSION_NAME) نباید خالی باشد.")

    bot_session_name = (env.get("TG_BOT_SESSION_NAME") or "telegram_bot_session").strip()
    if not bot_session_name:
        errors.append("نام فایل سشن ربات (TG_BOT_SESSION_NAME) نباید خالی باشد.")

    min_delay = _parse_float(env, "TG_MIN_DELAY_SEC", 4.0)
    max_delay = _parse_float(env, "TG_MAX_DELAY_SEC", 8.0)
    if min_delay < 0 or max_delay < min_delay:
        errors.append("بازهٔ مکث (TG_MIN_DELAY_SEC و TG_MAX_DELAY_SEC) نامعتبر است.")

    batch_size = _parse_int(env, "TG_BATCH_SIZE", 10) or 10
    if batch_size < 1:
        errors.append("TG_BATCH_SIZE باید حداقل ۱ باشد.")

    batch_pause_min = _parse_float(env, "TG_BATCH_PAUSE_MIN_SEC", 20.0)
    batch_pause_max = _parse_float(env, "TG_BATCH_PAUSE_MAX_SEC", 35.0)
    if batch_pause_min < 0 or batch_pause_max < batch_pause_min:
        errors.append("بازهٔ استراحت بین دسته‌ها نامعتبر است.")

    max_leaves = _parse_int(env, "TG_MAX_LEAVES_PER_RUN", 30) or 30
    if max_leaves < 1:
        errors.append("TG_MAX_LEAVES_PER_RUN باید حداقل ۱ باشد.")

    max_flood_wait = _parse_int(env, "TG_MAX_FLOOD_WAIT_SEC", 120) or 120
    if max_flood_wait < 0:
        errors.append("TG_MAX_FLOOD_WAIT_SEC نباید منفی باشد.")

    confirmation_ttl = _parse_int(env, "TG_CONFIRMATION_TTL_SEC", 120) or 120
    if confirmation_ttl < 15:
        errors.append("TG_CONFIRMATION_TTL_SEC باید حداقل ۱۵ ثانیه باشد.")

    if errors:
        raise ConfigError("تنظیمات ناقص یا نامعتبر است:\n- " + "\n- ".join(errors))

    assert api_id is not None
    return AppConfig(
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        owner_id=owner_id,
        allowed_user_ids=allowed_user_ids,
        sessions_dir=sessions_dir,
        session_name=session_name,
        bot_session_name=bot_session_name,
        min_delay_sec=min_delay,
        max_delay_sec=max_delay,
        batch_size=batch_size,
        batch_pause_min_sec=batch_pause_min,
        batch_pause_max_sec=batch_pause_max,
        max_leaves_per_run=max_leaves,
        max_flood_wait_sec=max_flood_wait,
        confirmation_ttl_sec=confirmation_ttl,
        flood_sleep_threshold=0,
    )
