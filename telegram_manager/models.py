"""Typed data models for accounts, dialogs, confirmations, and leave outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ChatKind(str, Enum):
    """Distinguishes channels, supergroups, and legacy basic groups."""

    CHANNEL = "کانال"
    SUPERGROUP = "سوپرگروه"
    BASIC_GROUP = "گروه عادی"


class LeaveStatus(str, Enum):
    """Outcome state for each selected chat during a leave batch."""

    LEFT = "خارج‌شده"
    ALREADY_LEFT = "قبلاً خارج شده بودید"
    SKIPPED = "ردشده"
    FAILED = "خطا"
    UNPROCESSED = "پردازش‌نشده"


@dataclass(frozen=True)
class AccountIdentity:
    """Verified identity of the active personal Telegram account."""

    user_id: int
    first_name: str
    last_name: str = ""
    username: str | None = None

    @property
    def display_name(self) -> str:
        full = f"{self.first_name} {self.last_name}".strip()
        return full or "(بدون نام)"

    def format_label(self) -> str:
        handle = f"@{self.username}" if self.username else "بدون نام کاربری"
        return f"{self.display_name} ({handle} | ID: {self.user_id})"


@dataclass(frozen=True)
class DialogItem:
    """Normalized metadata for a single channel, supergroup, or basic group."""

    chat_id: int
    title: str
    kind: ChatKind
    archived: bool
    muted: bool
    is_creator: bool
    is_admin: bool
    can_verify_status: bool = True
    username: str | None = None
    input_entity: Any = None

    @property
    def link(self) -> str:
        return f"https://t.me/{self.username}" if self.username else "(خصوصی)"

    @property
    def is_protected_role(self) -> bool:
        return self.is_creator or self.is_admin

    @property
    def role_label(self) -> str:
        if not self.can_verify_status:
            return "نامشخص (محافظت‌شده)"
        if self.is_creator:
            return "مالک"
        if self.is_admin:
            return "ادمین"
        return "عضو عادی"


@dataclass(frozen=True)
class DialogSnapshot:
    """Fresh dialog listing with separated counts per chat type."""

    account: AccountIdentity
    items: tuple[DialogItem, ...]
    fetched_at: datetime

    @property
    def channels_count(self) -> int:
        return sum(1 for item in self.items if item.kind == ChatKind.CHANNEL)

    @property
    def supergroups_count(self) -> int:
        return sum(1 for item in self.items if item.kind == ChatKind.SUPERGROUP)

    @property
    def channels_and_supergroups_count(self) -> int:
        return self.channels_count + self.supergroups_count

    @property
    def basic_groups_count(self) -> int:
        return sum(1 for item in self.items if item.kind == ChatKind.BASIC_GROUP)

    @property
    def archived_count(self) -> int:
        return sum(1 for item in self.items if item.archived)

    def by_id(self) -> dict[int, DialogItem]:
        return {item.chat_id: item for item in self.items}


@dataclass
class PendingConfirmation:
    """One-time, expiring confirmation record for an explicit leave request."""

    token: str
    requester_id: int
    account_id: int
    selected_targets: tuple[DialogItem, ...]
    protected_preview: tuple[tuple[DialogItem, str], ...]
    truncated_count: int
    created_at: datetime
    expires_at: datetime
    used: bool = False
    cancelled: bool = False

    def is_expired(self, now: datetime) -> bool:
        return now > self.expires_at


@dataclass(frozen=True)
class LeaveItemResult:
    """Result for a single target in a leave operation."""

    chat_id: int
    title: str
    kind: ChatKind
    status: LeaveStatus
    reason: str = ""


@dataclass(frozen=True)
class LeaveBatchResult:
    """Complete structured outcome of a leave batch."""

    account: AccountIdentity
    results: tuple[LeaveItemResult, ...]
    stopped_early: bool = False
    stop_reason: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def count_by_status(self, status: LeaveStatus) -> int:
        return sum(1 for r in self.results if r.status == status)
