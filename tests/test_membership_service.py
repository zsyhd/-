"""Offline unit tests with a simulated Telegram client (no live network calls)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import tempfile
from pathlib import Path
import unittest

from telegram_manager.config import AppConfig, load_dotenv_file, validate_config
from telegram_manager.errors import (
    AuthorizationError,
    ConfigError,
    ConfirmationError,
    DialogFetchError,
    OperationInProgressError,
    SelectionError,
    TelegramFloodWaitError,
    TelegramUserNotParticipantError,
)
from telegram_manager.models import ChatKind, LeaveStatus
from telegram_manager.selection import (
    parse_chat_ids,
    parse_row_indices,
    resolve_selection_targets,
)
from telegram_manager.service import (
    AuthorizationGuard,
    TELEGRAM_MAX_MESSAGE_CHARS,
    TelegramMembershipService,
    format_confirmation_preview,
    format_leave_batch_report,
    format_snapshot_pages,
)


@dataclass
class FakeNotifySettings:
    silent: bool = False
    mute_until: int | datetime | None = None


@dataclass
class FakeInnerDialog:
    notify_settings: FakeNotifySettings | None = None


@dataclass
class FakeEntity:
    id: int
    megagroup: bool = False
    creator: bool = False
    admin_rights: object | None = None
    username: str | None = None


@dataclass
class FakeDialog:
    id: int
    title: str
    is_channel: bool = True
    is_group: bool = False
    archived: bool = False
    migrated: bool = False
    entity: object | None = None
    dialog: FakeInnerDialog = field(default_factory=FakeInnerDialog)

    @property
    def input_entity(self) -> int:
        return self.id


@dataclass
class FakeUser:
    id: int
    first_name: str
    last_name: str = ""
    username: str | None = None


class SimulatedTelegramClient:
    """Offline fake Telethon v1 client recording calls and injecting failures."""

    def __init__(
        self,
        *,
        me: FakeUser,
        dialogs: list[FakeDialog],
        delete_behaviors: dict[int, list[object]] | None = None,
        fetch_error: Exception | None = None,
        delete_gate: asyncio.Event | None = None,
        delete_started: asyncio.Event | None = None,
    ) -> None:
        self.me = me
        self.dialogs = list(dialogs)
        self.delete_behaviors: dict[int, list[object]] = {
            k: list(v) for k, v in (delete_behaviors or {}).items()
        }
        self.fetch_error = fetch_error
        self.delete_gate = delete_gate
        self.delete_started = delete_started
        self.flood_sleep_threshold: int = 60  # Telethon v1 default before service overrides it
        self.iter_dialogs_calls: list[dict[str, object]] = []
        self.deleted_calls: list[int] = []

    async def get_me(self) -> FakeUser:
        return self.me

    async def iter_dialogs(self, *, ignore_migrated: bool = False):
        self.iter_dialogs_calls.append({"ignore_migrated": ignore_migrated})
        if self.fetch_error is not None:
            raise self.fetch_error
        for dialog in self.dialogs:
            if ignore_migrated and dialog.migrated:
                continue
            yield dialog

    async def delete_dialog(self, entity: int) -> None:
        self.deleted_calls.append(entity)
        if self.delete_started is not None:
            self.delete_started.set()
        if self.delete_gate is not None:
            await self.delete_gate.wait()

        queue = self.delete_behaviors.get(entity)
        if queue:
            action = queue.pop(0)
            if isinstance(action, Exception):
                raise action


def make_test_config(**overrides: object) -> AppConfig:
    base = dict(
        api_id=9876543,
        api_hash="a" * 32,
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        owner_id=555001,
        min_delay_sec=0.0,
        max_delay_sec=0.0,
        batch_size=10,
        batch_pause_min_sec=0.0,
        batch_pause_max_sec=0.0,
        max_leaves_per_run=30,
        max_flood_wait_sec=120,
        confirmation_ttl_sec=120,
        flood_sleep_threshold=0,
    )
    base.update(overrides)
    return AppConfig(**base)  # type: ignore[arg-type]


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class ConfigValidationTests(unittest.TestCase):
    def test_rejects_placeholder_api_credentials_and_missing_token(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            validate_config(
                {
                    "TG_API_ID": "123456",
                    "TG_API_HASH": "YOUR_API_HASH",
                    "TG_BOT_TOKEN": "",
                }
            )
        msg = str(ctx.exception)
        self.assertIn("TG_API_ID", msg)
        self.assertIn("TG_API_HASH", msg)
        self.assertIn("TG_BOT_TOKEN", msg)

    def test_valid_config_redacts_secrets_and_loads_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "# sample",
                        "TG_API_ID=7654321",
                        f"TG_API_HASH={'f' * 32}",
                        "TG_BOT_TOKEN=999999:ValidOfflineTokenPlaceholder123456",
                        "TG_OWNER_ID=424242",
                    ]
                ),
                encoding="utf-8",
            )
            loaded = load_dotenv_file(env_path)
            cfg = validate_config(loaded, require_bot_token=True, require_owner_id=True)
            self.assertEqual(cfg.api_id, 7654321)
            self.assertEqual(cfg.owner_id, 424242)
            self.assertEqual(cfg.flood_sleep_threshold, 0)
            rendered = repr(cfg)
            self.assertNotIn("f" * 32, rendered)
            self.assertNotIn("ValidOfflineTokenPlaceholder123456", rendered)

    def test_allowed_user_ids_parsing_and_validation(self) -> None:
        base_env = {
            "TG_API_ID": "7654321",
            "TG_API_HASH": "e" * 32,
            "TG_BOT_TOKEN": "999999:ValidOfflineTokenPlaceholder123456",
            "TG_ALLOWED_USER_IDS": "۱۱۱۱۱۱، ۲۲۲۲۲۲, 111111",
        }
        cfg = validate_config(base_env, require_bot_token=True, require_allowed_users=True)
        self.assertEqual(cfg.allowed_user_ids, (111111, 222222))

        bad_env = dict(base_env, TG_ALLOWED_USER_IDS="111111, not_a_number")
        with self.assertRaises(ConfigError):
            validate_config(bad_env, require_bot_token=True, require_allowed_users=True)

        empty_env = dict(base_env, TG_ALLOWED_USER_IDS="")
        with self.assertRaises(ConfigError):
            validate_config(empty_env, require_bot_token=True, require_allowed_users=True)


class SelectionParsingTests(unittest.TestCase):
    def test_persian_digits_commas_and_negative_channel_ids(self) -> None:
        valid = [-1001234567890, -100999888777, -100555]
        parsed = parse_chat_ids("-۱۰۰۱۲۳۴۵۶۷۸۹۰، -۱۰۰۹۹۹۸۸۸۷۷۷", valid)
        self.assertEqual(parsed, [-1001234567890, -100999888777])

    def test_invalid_or_unknown_id_never_silently_converts(self) -> None:
        valid = [-1001, -1002]
        with self.assertRaises(SelectionError):
            parse_chat_ids("-1001, -100999", valid)
        with self.assertRaises(SelectionError):
            parse_chat_ids("-1001, notanumber", valid)

    def test_huge_range_and_reversed_range_rejected(self) -> None:
        with self.assertRaises(SelectionError):
            parse_row_indices("1-5000", max_index=5000, max_range_span=100)
        with self.assertRaises(SelectionError):
            parse_row_indices("8-3", max_index=10)
        with self.assertRaises(SelectionError):
            parse_row_indices("1, abc", max_index=10)
        self.assertEqual(parse_row_indices("۱، ۳-۵", max_index=10), [1, 3, 4, 5])


class AccessControlTests(unittest.TestCase):
    def test_owner_allowed_unauthorized_forwarded_and_self_blocked(self) -> None:
        guard = AuthorizationGuard({555001})
        guard.verify_request(sender_id=555001)

        with self.assertRaises(AuthorizationError):
            guard.verify_request(sender_id=999999)
        with self.assertRaises(AuthorizationError):
            guard.verify_request(sender_id=555001, is_forwarded=True)
        with self.assertRaises(AuthorizationError):
            guard.verify_request(sender_id=555001, is_bot_or_self=True)


class MembershipServiceAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_separates_basic_groups_and_ignores_migrated(self) -> None:
        dialogs = [
            FakeDialog(
                id=-10010,
                title="News Channel",
                is_channel=True,
                is_group=False,
                archived=True,
                entity=FakeEntity(id=-10010, megagroup=False, username="news_ch"),
            ),
            FakeDialog(
                id=-10020,
                title="Dev Supergroup",
                is_channel=True,
                is_group=True,
                archived=False,
                entity=FakeEntity(id=-10020, megagroup=True),
            ),
            FakeDialog(
                id=-300,
                title="Family Basic Group",
                is_channel=False,
                is_group=True,
                archived=False,
                entity=FakeEntity(id=-300, megagroup=False),
            ),
            FakeDialog(
                id=-301,
                title="Old Migrated Group",
                is_channel=False,
                is_group=True,
                migrated=True,
                entity=FakeEntity(id=-301, megagroup=False),
            ),
        ]
        client = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara", username="sara_dev"),
            dialogs=dialogs,
        )
        service = TelegramMembershipService(client, make_test_config())
        self.assertEqual(client.flood_sleep_threshold, 0)

        snapshot = await service.fetch_snapshot()
        self.assertEqual(client.iter_dialogs_calls, [{"ignore_migrated": True}])
        self.assertEqual(snapshot.channels_count, 1)
        self.assertEqual(snapshot.supergroups_count, 1)
        self.assertEqual(snapshot.channels_and_supergroups_count, 2)
        self.assertEqual(snapshot.basic_groups_count, 1)
        self.assertEqual(snapshot.archived_count, 1)
        self.assertNotIn(-301, snapshot.by_id())

        # Verify default selection rejects casual row numbers like "1" when ID mode is used.
        with self.assertRaises(SelectionError):
            resolve_selection_targets("1", snapshot.items, allow_row_indices=False)

    async def test_pagination_stays_within_telegram_limit(self) -> None:
        dialogs = [
            FakeDialog(
                id=-100000 - i,
                title=f"Channel Number {i} " + ("عنوان طولانی " * 4),
                is_channel=True,
                entity=FakeEntity(id=-100000 - i, megagroup=False, username=f"ch_{i}"),
            )
            for i in range(60)
        ]
        client = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara"),
            dialogs=dialogs,
        )
        service = TelegramMembershipService(client, make_test_config())
        snapshot = await service.fetch_snapshot()
        pages = format_snapshot_pages(snapshot)
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertLessEqual(len(page), TELEGRAM_MAX_MESSAGE_CHARS)

    async def test_confirmation_expiry_replay_and_cancel(self) -> None:
        clock = FakeClock()
        dialogs = [
            FakeDialog(
                id=-1001,
                title="Channel A",
                entity=FakeEntity(id=-1001),
            )
        ]
        client = SimulatedTelegramClient(me=FakeUser(id=555001, first_name="Sara"), dialogs=dialogs)
        service = TelegramMembershipService(
            client, make_test_config(confirmation_ttl_sec=60), clock_fn=clock
        )
        snapshot = await service.fetch_snapshot()

        # 1. Expired confirmation is rejected
        c_expired = service.create_leave_confirmation(
            requester_id=555001, target_ids=[-1001], fresh_snapshot=snapshot
        )
        preview = format_confirmation_preview(c_expired, snapshot.account)
        self.assertIn("-1001", preview)
        clock.advance(61)
        with self.assertRaises(ConfirmationError):
            await service.execute_confirmed_leave(requester_id=555001, token=c_expired.token)
        self.assertEqual(client.deleted_calls, [])

        # 2. Cancelled confirmation is rejected
        c_cancel = service.create_leave_confirmation(
            requester_id=555001, target_ids=[-1001], fresh_snapshot=snapshot
        )
        self.assertTrue(service.cancel_confirmation(555001, c_cancel.token))
        with self.assertRaises(ConfirmationError):
            await service.execute_confirmed_leave(requester_id=555001, token=c_cancel.token)

        # 3. Valid one-time token succeeds once and fails on replay
        c_once = service.create_leave_confirmation(
            requester_id=555001, target_ids=[-1001], fresh_snapshot=snapshot
        )
        result = await service.execute_confirmed_leave(requester_id=555001, token=c_once.token)
        self.assertEqual(result.count_by_status(LeaveStatus.LEFT), 1)
        with self.assertRaises(ConfirmationError):
            await service.execute_confirmed_leave(requester_id=555001, token=c_once.token)

    async def test_creator_admin_and_unverified_protection_including_fresh_recheck(self) -> None:
        dialogs = [
            FakeDialog(
                id=-1001,
                title="My Owned Channel",
                entity=FakeEntity(id=-1001, creator=True),
            ),
            FakeDialog(
                id=-1002,
                title="Promoted Mid-Flight Channel",
                entity=FakeEntity(id=-1002, creator=False, admin_rights=None),
            ),
            FakeDialog(
                id=-1003,
                title="Unverified Status Channel",
                entity=FakeEntity(id=-1003, creator=False, admin_rights=None),
            ),
        ]
        client = SimulatedTelegramClient(me=FakeUser(id=555001, first_name="Sara"), dialogs=dialogs)
        service = TelegramMembershipService(client, make_test_config())
        snapshot = await service.fetch_snapshot()

        # Selecting only creator channel fails safely
        with self.assertRaises(SelectionError):
            service.create_leave_confirmation(
                requester_id=555001, target_ids=[-1001], fresh_snapshot=snapshot
            )

        # Select -1001 (protected), -1002 (initially member), -1003 (initially member)
        conf = service.create_leave_confirmation(
            requester_id=555001,
            target_ids=[-1001, -1002, -1003],
            fresh_snapshot=snapshot,
        )
        self.assertEqual(len(conf.protected_preview), 1)
        self.assertEqual([t.chat_id for t in conf.selected_targets], [-1002, -1003])

        # Mutate live state before confirm: user becomes admin in -1002, and -1003 loses verifiable entity
        client.dialogs[1].entity = FakeEntity(id=-1002, admin_rights={"delete_messages": True})
        client.dialogs[2].entity = None

        batch = await service.execute_confirmed_leave(requester_id=555001, token=conf.token)
        self.assertEqual(client.deleted_calls, [])
        self.assertEqual(batch.count_by_status(LeaveStatus.SKIPPED), 2)
        self.assertEqual(batch.count_by_status(LeaveStatus.LEFT), 0)

    async def test_concurrent_leave_blocked_by_lock(self) -> None:
        gate = asyncio.Event()
        started = asyncio.Event()
        dialogs = [
            FakeDialog(id=-1001, title="Channel 1", entity=FakeEntity(id=-1001)),
            FakeDialog(id=-1002, title="Channel 2", entity=FakeEntity(id=-1002)),
        ]
        client = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara"),
            dialogs=dialogs,
            delete_gate=gate,
            delete_started=started,
        )
        service = TelegramMembershipService(client, make_test_config())
        snapshot = await service.fetch_snapshot()

        c1 = service.create_leave_confirmation(
            requester_id=555001, target_ids=[-1001], fresh_snapshot=snapshot
        )
        task1 = asyncio.create_task(
            service.execute_confirmed_leave(requester_id=555001, token=c1.token)
        )
        await started.wait()

        c2 = service.create_leave_confirmation(
            requester_id=555002, target_ids=[-1002], fresh_snapshot=snapshot
        )
        with self.assertRaises(OperationInProgressError):
            await service.execute_confirmed_leave(requester_id=555002, token=c2.token)

        gate.set()
        res1 = await task1
        self.assertEqual(res1.count_by_status(LeaveStatus.LEFT), 1)

    async def test_flood_wait_61s_first_attempt_then_600s_second_attempt_halts_batch(
        self,
    ) -> None:
        """Exact required scenario: 61s FloodWait on attempt 1, then 600s on retry."""
        sleep_durations: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_durations.append(seconds)

        dialogs = [
            FakeDialog(id=-1001, title="Channel One", entity=FakeEntity(id=-1001)),
            FakeDialog(id=-1002, title="Channel Two", entity=FakeEntity(id=-1002)),
            FakeDialog(id=-1003, title="Channel Three", entity=FakeEntity(id=-1003)),
        ]
        client = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara"),
            dialogs=dialogs,
            delete_behaviors={
                -1001: [
                    TelegramFloodWaitError(61),
                    TelegramFloodWaitError(600),
                ]
            },
        )
        service = TelegramMembershipService(
            client,
            make_test_config(max_flood_wait_sec=120),
            sleep_fn=fake_sleep,
            jitter_fn=lambda lo, hi: 7.0,
        )
        snapshot = await service.fetch_snapshot()
        conf = service.create_leave_confirmation(
            requester_id=555001,
            target_ids=[-1001, -1002, -1003],
            fresh_snapshot=snapshot,
        )

        batch = await service.execute_confirmed_leave(requester_id=555001, token=conf.token)

        # Attempt 1 waited 61 + 7 = 68s, retried -1001 once, hit 600s FloodWait, and STOPPED.
        self.assertEqual(sleep_durations, [68.0])
        self.assertEqual(client.deleted_calls, [-1001, -1001])
        self.assertTrue(batch.stopped_early)
        self.assertIn("600", batch.stop_reason)
        self.assertEqual(batch.count_by_status(LeaveStatus.LEFT), 0)
        self.assertEqual(batch.count_by_status(LeaveStatus.FAILED), 0)
        self.assertEqual(batch.count_by_status(LeaveStatus.UNPROCESSED), 3)

        report_text = format_leave_batch_report(batch)
        self.assertIn("پردازش‌نشده: 3", report_text)
        self.assertIn("600", report_text)

    async def test_flood_wait_during_fetch_and_send_and_already_left(self) -> None:
        client = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara"),
            dialogs=[],
            fetch_error=TelegramFloodWaitError(90),
        )
        service = TelegramMembershipService(client, make_test_config())
        with self.assertRaises(DialogFetchError) as ctx:
            await service.fetch_snapshot()
        self.assertEqual(ctx.exception.wait_seconds, 90)

        # Test UserNotParticipantError handling
        dialogs = [FakeDialog(id=-1005, title="Already Left", entity=FakeEntity(id=-1005))]
        client2 = SimulatedTelegramClient(
            me=FakeUser(id=555001, first_name="Sara"),
            dialogs=dialogs,
            delete_behaviors={-1005: [TelegramUserNotParticipantError()]},
        )
        service2 = TelegramMembershipService(client2, make_test_config())
        snap2 = await service2.fetch_snapshot()
        conf2 = service2.create_leave_confirmation(
            requester_id=555001, target_ids=[-1005], fresh_snapshot=snap2
        )
        batch2 = await service2.execute_confirmed_leave(requester_id=555001, token=conf2.token)
        self.assertEqual(batch2.count_by_status(LeaveStatus.ALREADY_LEFT), 1)

        # Test outbound report FloodWait guard
        calls = {"n": 0}
        slept: list[float] = []

        async def sleep_rec(sec: float) -> None:
            slept.append(sec)

        service3 = TelegramMembershipService(
            client2, make_test_config(), sleep_fn=sleep_rec
        )

        async def flaky_send() -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TelegramFloodWaitError(5)
            return "sent"

        self.assertEqual(await service3.send_with_flood_control(flaky_send), "sent")
        self.assertEqual(slept, [6.0])


if __name__ == "__main__":
    unittest.main()
