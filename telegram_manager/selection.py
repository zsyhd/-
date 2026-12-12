"""Strict parsing for Telegram chat IDs and optional row-index ranges."""

from __future__ import annotations

import re
from typing import Iterable

from .errors import SelectionError
from .models import DialogItem

_DIGIT_TRANSLATION = str.maketrans(
    {
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
        "،": ",",
        "؛": ",",
        "–": "-",
        "—": "-",
        "−": "-",
    }
)

_CHAT_ID_RE = re.compile(r"^-?\d+$")
_ROW_RANGE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")
_ROW_SINGLE_RE = re.compile(r"^\d+$")


def normalize_input(raw_text: str) -> str:
    """Normalize Persian/Arabic digits, Persian commas, and Unicode dashes."""
    return raw_text.translate(_DIGIT_TRANSLATION).strip()


def _split_tokens(normalized: str) -> list[str]:
    """Split comma/newline/whitespace-separated tokens while preserving ranges like '5 - 8'."""
    parts: list[str] = []
    for comma_chunk in normalized.split(","):
        chunk = comma_chunk.strip()
        if not chunk:
            continue
        # If the chunk is a range with spaces around '-', keep it together.
        if _ROW_RANGE_RE.match(chunk):
            parts.append(chunk)
            continue
        for token in chunk.split():
            if token:
                parts.append(token)
    return parts


def parse_chat_ids(raw_text: str, valid_ids: Iterable[int]) -> list[int]:
    """Parse explicit Telegram numeric IDs (e.g. -1001234567890) strictly against fresh IDs.

    Never silently drops invalid tokens or maps them to different chats.
    """
    normalized = normalize_input(raw_text)
    if not normalized:
        raise SelectionError("هیچ شناسهٔ عددی وارد نشده است.")

    valid_set = set(valid_ids)
    tokens = _split_tokens(normalized)
    if not tokens:
        raise SelectionError("هیچ شناسهٔ عددی معتبری در ورودی پیدا نشد.")

    invalid_tokens: list[str] = []
    unknown_ids: list[int] = []
    selected: list[int] = []
    seen: set[int] = set()

    for token in tokens:
        if not _CHAT_ID_RE.match(token):
            invalid_tokens.append(token)
            continue
        chat_id = int(token)
        if chat_id not in valid_set:
            unknown_ids.append(chat_id)
            continue
        if chat_id not in seen:
            selected.append(chat_id)
            seen.add(chat_id)

    if invalid_tokens or unknown_ids:
        problems: list[str] = []
        if invalid_tokens:
            problems.append(
                "مقادیر نامعتبر: " + "، ".join(invalid_tokens[:5])
            )
        if unknown_ids:
            problems.append(
                "شناسه‌های ناموجود در فهرست تازهٔ حساب: "
                + "، ".join(str(x) for x in unknown_ids[:5])
            )
        raise SelectionError(
            "ورودی انتخاب نامعتبر است و هیچ خروجی انجام نشد. " + " | ".join(problems)
        )

    return selected


def parse_row_indices(
    raw_text: str,
    max_index: int,
    *,
    max_range_span: int = 100,
) -> list[int]:
    """Parse 1-based row numbers and bounded ranges strictly without silent drops."""
    if max_index < 1:
        raise SelectionError("فهرست فعلی خالی است و ردیفی برای انتخاب وجود ندارد.")

    normalized = normalize_input(raw_text)
    if not normalized:
        raise SelectionError("ورودی خالی است.")

    tokens = _split_tokens(normalized)
    if not tokens:
        raise SelectionError("هیچ شمارهٔ ردیفی در ورودی یافت نشد.")

    selected: list[int] = []
    seen: set[int] = set()

    for token in tokens:
        if token.startswith("-"):
            raise SelectionError(
                f"مقدار «{token}» شمارهٔ ردیف نیست؛ اگر قصد انتخاب با شناسهٔ عددی کانال را دارید، "
                "از حالت انتخاب با شناسه (ID) استفاده کنید."
            )

        range_match = _ROW_RANGE_RE.match(token)
        if range_match:
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            if start > end:
                raise SelectionError(
                    f"بازهٔ «{token}» معکوس است (ابتدای بازه نباید از انتهای آن بزرگ‌تر باشد)."
                )
            span = end - start + 1
            if span > max_range_span:
                raise SelectionError(
                    f"بازهٔ «{token}» بیش از حد بزرگ است (حداکثر {max_range_span} مورد در هر بازه مجاز است)."
                )
            if start < 1 or end > max_index:
                raise SelectionError(
                    f"بازهٔ «{token}» خارج از محدودهٔ فهرست فعلی (۱ تا {max_index}) است."
                )
            for idx in range(start, end + 1):
                if idx not in seen:
                    selected.append(idx)
                    seen.add(idx)
            continue

        if _ROW_SINGLE_RE.match(token):
            idx = int(token)
            if idx < 1 or idx > max_index:
                raise SelectionError(
                    f"شمارهٔ ردیف «{idx}» خارج از محدودهٔ ۱ تا {max_index} است."
                )
            if idx not in seen:
                selected.append(idx)
                seen.add(idx)
            continue

        raise SelectionError(
            f"مقدار «{token}» نامعتبر است. ورودی اشتباه به‌صورت خودکار اصلاح نمی‌شود."
        )

    if not selected:
        raise SelectionError("هیچ ردیف معتبری انتخاب نشد.")
    return selected


def resolve_selection_targets(
    raw_text: str,
    items: list[DialogItem] | tuple[DialogItem, ...],
    *,
    allow_row_indices: bool = False,
    max_range_span: int = 100,
) -> list[DialogItem]:
    """Resolve user input into DialogItem targets using IDs (and optionally row indices).

    By default, only exact numeric Telegram chat IDs from the fresh snapshot are accepted
    so that a casual number cannot accidentally match a row.
    """
    if not items:
        raise SelectionError("فهرست کانال‌ها و گروه‌ها خالی است.")

    by_id = {item.chat_id: item for item in items}
    if not allow_row_indices:
        ids = parse_chat_ids(raw_text, by_id.keys())
        return [by_id[cid] for cid in ids]

    normalized = normalize_input(raw_text)
    tokens = _split_tokens(normalized)
    if not tokens:
        raise SelectionError("هیچ موردی وارد نشده است.")

    # Do not silently mix negative IDs and positive row numbers in one ambiguous string.
    has_negative_id = any(t.startswith("-") for t in tokens)
    if has_negative_id:
        ids = parse_chat_ids(raw_text, by_id.keys())
        return [by_id[cid] for cid in ids]

    indices = parse_row_indices(raw_text, len(items), max_range_span=max_range_span)
    return [items[idx - 1] for idx in indices]
