"""Offline tests for 2-user strict isolation and inline-button Bot UI flows."""

from __future__ import annotations

import unittest

from telegram_manager.bot_controller import TelegramBotController
from telegram_manager.errors import AuthorizationError
from telegram_manager.registry import IsolatedAccountRegistry, safe_user_session_path
from telegram_manager.service import TELEGRAM_MAX_MESSAGE_CHARS, TelegramMembershipService

from tests.test_membership_service import (
    FakeDialog,
    FakeEntity,
    FakeUser,
    SimulatedTelegramClient,
    make_test_config,
)


class TwoUserIsolationAndBotUITests(unittest.IsolatedAsyncioTestCase):
    def _build_two_user_controller(self):
        client_a = SimulatedTelegramClient(
            me=FakeUser(id=1001, first_name="Ali", username="ali_one"),
            dialogs=[
                FakeDialog(
                    id=-100101,
                    title="Ali Channel 1",
                    archived=True,
                    entity=FakeEntity(id=-100101, username="ali_ch1"),
                ),
                FakeDialog(
                    id=-100102,
                    title="Ali Admin Channel",
                    entity=FakeEntity(id=-100102, admin_rights={"post_messages": True}),
                ),
            ],
        )
        client_b = SimulatedTelegramClient(
            me=FakeUser(id=2002, first_name="Sara", username="sara_two"),
            dialogs=[
                FakeDialog(
                    id=-100201,
                    title="Sara Channel 1",
                    archived=False,
                    entity=FakeEntity(id=-100201, username="sara_ch1"),
                ),
            ],
        )
        service_a = TelegramMembershipService(client_a, make_test_config(owner_id=1001))
        service_b = TelegramMembershipService(client_b, make_test_config(owner_id=2002))
        registry = IsolatedAccountRegistry({1001: service_a, 2002: service_b})
        controller = TelegramBotController(registry)
        return controller, client_a, client_b, service_a, service_b

    async def test_two_users_are_strictly_isolated_and_third_user_is_blocked(self) -> None:
        controller, client_a, client_b, _, _ = self._build_two_user_controller()

        # Unauthorized 3rd user cannot use the bot at all
        res_unauth = await controller.handle_message(sender_id=9999, text="/start")
        self.assertIn("مجوز", res_unauth.messages[0])
        self.assertEqual(res_unauth.buttons, ())

        # User A sees only User A's channels
        list_a = await controller.handle_callback(sender_id=1001, data="menu:list")
        self.assertIn("Ali Channel 1", list_a.messages[0])
        self.assertNotIn("Sara Channel 1", list_a.messages[0])

        # User B sees only User B's channels
        list_b = await controller.handle_callback(sender_id=2002, data="menu:list")
        self.assertIn("Sara Channel 1", list_b.messages[0])
        self.assertNotIn("Ali Channel 1", list_b.messages[0])

        # User A creates a leave confirmation token for -100101
        preview_a = await controller.handle_message(sender_id=1001, text="/leave -100101")
        confirm_btn = preview_a.buttons[0][0]
        self.assertTrue(confirm_btn.callback_data.startswith("confirm:"))

        # User B tries to hijack User A's confirm callback -> REJECTED!
        hijack = await controller.handle_callback(sender_id=2002, data=confirm_btn.callback_data)
        self.assertIn("نامعتبر", hijack.messages[0])
        self.assertEqual(client_a.deleted_calls, [])
        self.assertEqual(client_b.deleted_calls, [])

        # User B tries to leave User A's channel ID directly -> REJECTED!
        cross_leave = await controller.handle_message(sender_id=2002, text="/leave -100101")
        self.assertIn("ناموجود", cross_leave.messages[0])
        self.assertEqual(client_a.deleted_calls, [])

    async def test_session_identity_mismatch_blocks_access(self) -> None:
        # Misconfigured session: mapped to user 1001, but logged in as 2002!
        swapped_client = SimulatedTelegramClient(
            me=FakeUser(id=2002, first_name="WrongAccount"),
            dialogs=[],
        )
        service = TelegramMembershipService(swapped_client, make_test_config(owner_id=1001))
        registry = IsolatedAccountRegistry({1001: service})
        controller = TelegramBotController(registry)

        res = await controller.handle_message(sender_id=1001, text="/start")
        self.assertIn("عدم تطابق هویت نشست", res.messages[0])
        self.assertEqual(res.buttons, ())

    async def test_casual_numbers_and_forwarded_commands_never_leave(self) -> None:
        controller, client_a, _, _, _ = self._build_two_user_controller()

        # Casual number / chat ID without entering selection mode does nothing
        r1 = await controller.handle_message(sender_id=1001, text="1")
        self.assertIn("خروج نمی‌شود", r1.messages[0])
        r2 = await controller.handle_message(sender_id=1001, text="-100101")
        self.assertIn("خروج نمی‌شود", r2.messages[0])

        # Forwarded /leave command is blocked
        r_fwd = await controller.handle_message(
            sender_id=1001, text="/leave -100101", is_forwarded=True
        )
        self.assertIn("فورواردشده", r_fwd.messages[0])

        # Self/bot-originated message is blocked
        r_self = await controller.handle_message(
            sender_id=1001, text="/leave -100101", is_bot_or_self=True
        )
        self.assertIn("خود برنامه", r_self.messages[0])
        self.assertEqual(client_a.deleted_calls, [])

    async def test_full_inline_button_picker_preview_confirm_and_file_export(self) -> None:
        controller, client_a, _, _, _ = self._build_two_user_controller()

        # 1. File export works without leaving
        file_res = await controller.handle_callback(sender_id=1001, data="menu:file")
        self.assertEqual(file_res.document_name, "memberships_1001.txt")
        self.assertIsNotNone(file_res.document_content)
        self.assertIn("Ali Channel 1", file_res.document_content or "")
        self.assertEqual(client_a.deleted_calls, [])

        # 2. Enter inline selection picker
        pick_res = await controller.handle_callback(sender_id=1001, data="menu:select")
        self.assertIn("انتخاب موارد برای خروج", pick_res.messages[0])

        # 3. Attempting to toggle an admin channel is blocked with protection alert
        admin_tog = await controller.handle_callback(sender_id=1001, data="tog:-100102:0")
        self.assertIn("محافظت", admin_tog.messages[0])

        # 4. Toggle normal channel -100101, preview, then confirm
        tog_ok = await controller.handle_callback(sender_id=1001, data="tog:-100101:0")
        self.assertIn("تعداد انتخاب‌شده: 1", tog_ok.messages[0])

        preview = await controller.handle_callback(sender_id=1001, data="pick:preview")
        self.assertIn("Ali Channel 1", preview.messages[0])
        self.assertIn("-100101", preview.messages[0])
        self.assertLessEqual(len(preview.messages[0]), TELEGRAM_MAX_MESSAGE_CHARS)

        confirm_cb = preview.buttons[0][0].callback_data
        done = await controller.handle_callback(sender_id=1001, data=confirm_cb)
        self.assertIn("خارج‌شده: 1", done.messages[0])
        self.assertEqual(client_a.deleted_calls, [-100101])

    def test_safe_session_path_validation(self) -> None:
        p = safe_user_session_path("/tmp/tg_sessions", 12345)
        self.assertEqual(p.name, "user_12345")
        with self.assertRaises(ValueError):
            safe_user_session_path("/tmp/tg_sessions", -1)


if __name__ == "__main__":
    unittest.main()
