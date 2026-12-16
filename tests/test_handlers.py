"""Handler tests using fake Telegram objects (no internet, no bot token needed).

They need the python-telegram-bot package to be installed; otherwise they are skipped.
"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

try:
    import telegram  # noqa: F401
    from telegram.ext import ConversationHandler

    from telegram import Update

    from bot import app as app_module
    from bot.handlers import contributions as ch
    from bot.handlers import groups as gh
    from bot.handlers import payment_details as pdh
    from bot.handlers import corrections as corh
    from bot.handlers import cycles as cyh
    from bot.handlers import payouts as ph
    from bot.handlers import receipts as rch
    from bot.handlers import reports as rph
    from bot.handlers import statements as sth
    from bot.handlers import reminders as rmh
    from bot.handlers import rotation as rh
    from bot.handlers import start as sh
    HAVE_PTB = True
except ImportError:
    HAVE_PTB = False

from bot.db import Database
from bot.services import contributions as csvc
from bot.services import payouts as psvc
from bot.services import reports as rpsvc
from bot.services import reminders as rsvc
from bot.services import groups, rotation, users
from tests.helpers import fake_receipt


def tg_user(tg_id, name="User", username=None):
    return SimpleNamespace(id=tg_id, full_name=name, username=username)


def make_context(db, args=None, user_data=None):
    bot = SimpleNamespace(username="ajo_test_bot", send_message=AsyncMock(), send_photo=AsyncMock(),
                          send_document=AsyncMock())
    return SimpleNamespace(bot=bot, bot_data={"db": db}, args=args or [],
                           user_data=user_data if user_data is not None else {})


def message_update(user, text=""):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    return SimpleNamespace(effective_user=user, message=message, callback_query=None)


def photo_update(user, file_id="F-1", unique_id="U-1"):
    """A message that carries a photo (Telegram lists several sizes; the last is the biggest)."""
    small = SimpleNamespace(file_id=file_id + "-small", file_unique_id=unique_id + "-small")
    big = SimpleNamespace(file_id=file_id, file_unique_id=unique_id)
    message = SimpleNamespace(text=None, photo=(small, big), document=None, reply_text=AsyncMock())
    return SimpleNamespace(effective_user=user, message=message, callback_query=None)


def document_update(user, mime="application/pdf", file_id="D-1", unique_id="DU-1"):
    document = SimpleNamespace(file_id=file_id, file_unique_id=unique_id, mime_type=mime)
    message = SimpleNamespace(text=None, photo=(), document=document, reply_text=AsyncMock())
    return SimpleNamespace(effective_user=user, message=message, callback_query=None)


def callback_update(user, data):
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(data=data, from_user=user, message=message,
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    return SimpleNamespace(effective_user=user, callback_query=query, message=None)


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


@unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
class HandlerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin_tg, self.bola_tg, self.chidi_tg = tg_user(1, "Admin A"), tg_user(2, "Bola <b>"), tg_user(3, "Chidi")
        self.admin = users.get_or_create_user(self.db, 1, "Admin A")
        self.bola = users.get_or_create_user(self.db, 2, "Bola <b>")
        self.group = groups.create_group(
            self.db, self.admin["id"], "Market Ajo", 500_000, "weekly", 4,
            date.today() + timedelta(days=3),
        )

    def ctx(self, **kwargs):
        return make_context(self.db, **kwargs)


class StartTests(HandlerTestCase):
    async def test_start_registers_user_and_shows_help(self):
        update, context = message_update(tg_user(50, "New Person")), self.ctx()
        await sh.start(update, context)
        update.message.reply_text.assert_awaited_once()
        self.assertIn("/newgroup", update.message.reply_text.await_args.args[0])
        self.assertEqual(users.get_or_create_user(self.db, 50, "New Person")["name"], "New Person")

    async def test_invite_link_sends_request_to_admin_with_buttons(self):
        update = message_update(self.bola_tg)
        context = self.ctx(args=[f"join_{self.group['invite_code']}"])
        await sh.start(update, context)

        self.assertIn("sent to the group admin", update.message.reply_text.await_args.args[0])
        sent = context.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 1)
        self.assertIn("Bola &lt;b&gt;", sent["text"])  # names are escaped
        callbacks = [b.callback_data for b in buttons(sent["reply_markup"])]
        self.assertEqual(len(callbacks), 2)
        self.assertTrue(callbacks[0].startswith("jr:") and callbacks[0].endswith(":y"))
        self.assertTrue(callbacks[1].endswith(":n"))

    async def test_bad_invite_link(self):
        update = message_update(self.bola_tg)
        await sh.start(update, self.ctx(args=["join_wrongcode"]))
        self.assertIn("not valid", update.message.reply_text.await_args.args[0])


class JoinDecisionTests(HandlerTestCase):
    def pending_member_id(self):
        return groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]["id"]

    async def test_admin_approves_and_member_is_notified(self):
        member_id = self.pending_member_id()
        update, context = callback_update(self.admin_tg, f"jr:{member_id}:y"), self.ctx()
        await gh.join_decision(update, context)

        update.callback_query.edit_message_text.assert_awaited_once()
        self.assertIn("approved", update.callback_query.edit_message_text.await_args.args[0])
        self.assertEqual(context.bot.send_message.await_args.kwargs["chat_id"], 2)
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 2)

    async def test_admin_rejects(self):
        member_id = self.pending_member_id()
        update, context = callback_update(self.admin_tg, f"jr:{member_id}:n"), self.ctx()
        await gh.join_decision(update, context)
        self.assertIn("not approved", context.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 1)

    async def test_stranger_cannot_decide_and_cannot_overwrite_admin_message(self):
        member_id = self.pending_member_id()
        update, context = callback_update(self.bola_tg, f"jr:{member_id}:y"), self.ctx()
        await gh.join_decision(update, context)
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 1)


class NewGroupFlowTests(HandlerTestCase):
    async def test_full_conversation_creates_group(self):
        data = {}
        context = self.ctx(user_data=data)
        user = tg_user(7, "Fatima")
        start_date = (date.today() + timedelta(days=5)).isoformat()

        self.assertEqual(await gh.newgroup_start(message_update(user), context), gh.NAME)
        self.assertEqual(await gh.got_name(message_update(user, "Office Adashi"), context), gh.AMOUNT)
        amount_update = message_update(user, "2,500")
        self.assertEqual(await gh.got_amount(amount_update, context), gh.FREQ)
        freq_buttons = [b.callback_data for b in buttons(amount_update.message.reply_text.await_args.kwargs["reply_markup"])]
        self.assertEqual(freq_buttons, ["freq:daily", "freq:weekly", "freq:monthly"])
        self.assertEqual(await gh.got_freq(callback_update(user, "freq:monthly"), context), gh.SIZE)
        self.assertEqual(await gh.got_size(message_update(user, "10"), context), gh.START)
        start_update = message_update(user, start_date)
        self.assertEqual(await gh.got_start(start_update, context), gh.CONFIRM)
        self.assertIn("Office Adashi", start_update.message.reply_text.await_args.args[0])
        self.assertIn("₦2,500 monthly", start_update.message.reply_text.await_args.args[0])

        confirm = callback_update(user, "ng:yes")
        self.assertEqual(await gh.newgroup_confirm(confirm, context), ConversationHandler.END)
        final_text = confirm.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("https://t.me/ajo_test_bot?start=join_", final_text)
        self.assertEqual(data, {})  # form data cleared

        me = users.get_or_create_user(self.db, 7, "Fatima")
        created = [g for g in groups.list_user_groups(self.db, me["id"]) if g["name"] == "Office Adashi"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["contribution_kobo"], 250_000)
        self.assertEqual(created[0]["max_members"], 10)

    async def test_bad_answers_keep_the_same_step(self):
        context, user = self.ctx(), tg_user(7, "Fatima")
        self.assertEqual(await gh.got_name(message_update(user, "A"), context), gh.NAME)
        self.assertEqual(await gh.got_amount(message_update(user, "abc"), context), gh.AMOUNT)
        self.assertEqual(await gh.got_size(message_update(user, "1"), context), gh.SIZE)
        self.assertEqual(await gh.got_size(message_update(user, "many"), context), gh.SIZE)
        self.assertEqual(await gh.got_start(message_update(user, "soon"), context), gh.START)
        past = (date.today() - timedelta(days=1)).isoformat()
        self.assertEqual(await gh.got_start(message_update(user, past), context), gh.START)

    async def test_cancel_clears_and_ends(self):
        data = {"ng_name": "x"}
        update = message_update(tg_user(7))
        self.assertEqual(await gh.newgroup_cancel(update, self.ctx(user_data=data)), ConversationHandler.END)
        self.assertEqual(data, {})

    async def test_declining_at_the_summary_creates_nothing(self):
        context, user = self.ctx(user_data={"ng_name": "x"}), tg_user(7, "Fatima")
        result = await gh.newgroup_confirm(callback_update(user, "ng:no"), context)
        self.assertEqual(result, ConversationHandler.END)
        me = users.get_or_create_user(self.db, 7, "Fatima")
        self.assertEqual(groups.list_user_groups(self.db, me["id"]), [])


class MyGroupsTests(HandlerTestCase):
    async def test_empty_list_guides_the_user(self):
        update = message_update(tg_user(99, "Nobody"))
        await gh.mygroups(update, self.ctx())
        self.assertIn("/newgroup", update.message.reply_text.await_args.args[0])

    async def test_lists_groups_and_shows_detail_with_invite_link_to_admin(self):
        update = message_update(self.admin_tg)
        await gh.mygroups(update, self.ctx())
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(buttons(markup)[0].callback_data, f"grp:{self.group['id']}")
        self.assertIn("admin", buttons(markup)[0].text)

        tap = callback_update(self.admin_tg, f"grp:{self.group['id']}")
        await gh.group_detail(tap, self.ctx())
        text = tap.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Market Ajo", text)
        self.assertIn(f"start=join_{self.group['invite_code']}", text)
        self.assertIn("₦5,000 weekly", text)

    async def test_non_member_gets_popup_not_group_details(self):
        tap = callback_update(self.bola_tg, f"grp:{self.group['id']}")
        await gh.group_detail(tap, self.ctx())
        tap.callback_query.edit_message_text.assert_not_awaited()
        self.assertTrue(tap.callback_query.answer.await_args.kwargs.get("show_alert"))

    async def test_regular_member_does_not_see_invite_link_or_admin_buttons(self):
        member = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        tap = callback_update(self.bola_tg, f"grp:{self.group['id']}")
        await gh.group_detail(tap, self.ctx())
        kwargs = tap.callback_query.edit_message_text.await_args.kwargs
        self.assertNotIn("Invite link", tap.callback_query.edit_message_text.await_args.args[0])
        self.assertIsNone(kwargs["reply_markup"])

    async def test_admin_sees_approve_and_remove_buttons(self):
        pending = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]
        tap = callback_update(self.admin_tg, f"grp:{self.group['id']}")
        await gh.group_detail(tap, self.ctx())
        data = [b.callback_data for b in buttons(tap.callback_query.edit_message_text.await_args.kwargs["reply_markup"])]
        self.assertEqual(data, [f"jr:{pending['id']}:y", f"jr:{pending['id']}:n", f"pd:{self.group['id']}"])


class RemoveMemberTests(HandlerTestCase):
    async def test_admin_removes_member_and_member_is_told(self):
        member = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        update, context = callback_update(self.admin_tg, f"rm:{member['id']}"), self.ctx()
        await gh.remove_member_callback(update, context)
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 1)
        self.assertEqual(context.bot.send_message.await_args.kwargs["chat_id"], 2)

    async def test_member_cannot_remove_others(self):
        member = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        update, context = callback_update(self.bola_tg, f"rm:{member['id']}"), self.ctx()
        await gh.remove_member_callback(update, context)
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 2)
        self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))


# ------------------------------------------------------------------ Sprint 2
class RotationHandlerTestCase(HandlerTestCase):
    def setUp(self):
        super().setUp()
        self.chidi = users.get_or_create_user(self.db, 3, "Chidi")
        self.gid = self.group["id"]

    def join(self, user):
        member = groups.request_to_join(self.db, user["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        return member

    @staticmethod
    def edited(update):
        call = update.callback_query.edit_message_text.await_args
        markup = call.kwargs.get("reply_markup")
        return call.args[0], ([b.callback_data for b in buttons(markup)] if markup else [])

    @staticmethod
    def alert_text(update):
        call = update.callback_query.answer.await_args
        return call.args[0] if call.args else ""

    async def open_group(self, tg):
        tap = callback_update(tg, f"grp:{self.gid}")
        await gh.group_detail(tap, self.ctx())
        return tap


class GroupButtonsTests(RotationHandlerTestCase):
    async def test_admin_alone_sees_no_order_buttons_and_a_hint(self):
        text, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertEqual(callbacks, [f"pd:{self.gid}"])  # only the payment-details button
        self.assertIn("share the invite link", text)

    async def test_buttons_follow_progress(self):
        self.join(self.bola)
        text, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"ordr:{self.gid}", callbacks)
        self.assertIn(f"ordm:{self.gid}", callbacks)
        self.assertNotIn(f"strt:{self.gid}", callbacks)
        self.assertIn("draw or set the payout order", text)

        rotation.draw_order(self.db, self.admin["id"], self.gid)
        text, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"strt:{self.gid}", callbacks)
        self.assertIn(f"sch:{self.gid}", callbacks)
        self.assertIn("Payout order (random draw)", text)

        _, member_callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertEqual(member_callbacks, [f"sch:{self.gid}"])


class DrawHandlerTests(RotationHandlerTestCase):
    async def test_draw_saves_order_and_tells_the_other_members(self):
        self.join(self.bola)
        self.join(self.chidi)
        update, context = callback_update(self.admin_tg, f"ordr:{self.gid}"), self.ctx()
        await rh.draw_order_callback(update, context)

        self.assertTrue(groups.get_group_detail(self.db, self.gid, self.admin["id"])["order_set"])
        calls = context.bot.send_message.await_args_list
        self.assertEqual(sorted(c.kwargs["chat_id"] for c in calls), [2, 3])
        self.assertIn("drew the payout order", calls[0].kwargs["text"])
        self.assertIn("Market Ajo", calls[0].kwargs["text"])

    async def test_a_member_cannot_draw(self):
        self.join(self.bola)
        update, context = callback_update(self.bola_tg, f"ordr:{self.gid}"), self.ctx()
        await rh.draw_order_callback(update, context)
        self.assertFalse(groups.get_group_detail(self.db, self.gid, self.admin["id"])["order_set"])
        self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))
        context.bot.send_message.assert_not_awaited()


class ManualOrderTests(RotationHandlerTestCase):
    async def test_full_flow_with_undo(self):
        bola, chidi = self.join(self.bola), self.join(self.chidi)
        admin_member = groups.list_members(self.db, self.gid)[0]["member_id"]
        context = self.ctx()  # one context for every tap, like a real chat

        start = callback_update(self.admin_tg, f"ordm:{self.gid}")
        await rh.order_manual_start(start, context)
        text, callbacks = self.edited(start)
        self.assertIn("Who collects first?", text)
        self.assertEqual(len(callbacks), 4)  # three people + Cancel

        pick = callback_update(self.admin_tg, f"ordp:{self.gid}:{chidi['id']}")
        await rh.order_pick(pick, context)
        text, callbacks = self.edited(pick)
        self.assertIn("1. Chidi", text)
        self.assertIn("number 2", text)
        self.assertIn(f"ordu:{self.gid}", callbacks)

        undo = callback_update(self.admin_tg, f"ordu:{self.gid}")
        await rh.order_undo(undo, context)
        self.assertIn("Who collects first?", self.edited(undo)[0])

        for member_id in (chidi["id"], bola["id"], admin_member):
            await rh.order_pick(callback_update(self.admin_tg, f"ordp:{self.gid}:{member_id}"), context)

        self.assertNotIn(rh.DRAFT_KEY, context.user_data)
        order = rotation.get_schedule(self.db, self.gid, self.admin["id"])["order"]
        self.assertEqual([m["member_id"] for m in order], [chidi["id"], bola["id"], admin_member])
        self.assertEqual(sorted(c.kwargs["chat_id"] for c in context.bot.send_message.await_args_list), [2, 3])

    async def test_expired_or_invalid_picks_are_refused(self):
        bola = self.join(self.bola)
        self.join(self.chidi)
        fresh = self.ctx()
        update = callback_update(self.admin_tg, f"ordp:{self.gid}:{bola['id']}")
        await rh.order_pick(update, fresh)
        self.assertIn("expired", self.alert_text(update))

        context = self.ctx()
        await rh.order_manual_start(callback_update(self.admin_tg, f"ordm:{self.gid}"), context)
        stranger_id = groups.request_to_join(self.db, users.get_or_create_user(self.db, 9, "Out")["id"],
                                             self.group["invite_code"])["member"]["id"]
        update = callback_update(self.admin_tg, f"ordp:{self.gid}:{stranger_id}")
        await rh.order_pick(update, context)
        self.assertIn("choose someone from the list", self.alert_text(update))
        self.assertEqual(context.user_data[rh.DRAFT_KEY]["picked"], [])

    async def test_a_member_cannot_start_the_manual_flow(self):
        self.join(self.bola)
        update, context = callback_update(self.bola_tg, f"ordm:{self.gid}"), self.ctx()
        await rh.order_manual_start(update, context)
        self.assertNotIn(rh.DRAFT_KEY, context.user_data)
        self.assertIn("Only the group admin", self.alert_text(update))

    async def test_cancel_discards_the_draft(self):
        self.join(self.bola)
        context = self.ctx()
        await rh.order_manual_start(callback_update(self.admin_tg, f"ordm:{self.gid}"), context)
        await rh.order_cancel(callback_update(self.admin_tg, f"ordx:{self.gid}"), context)
        self.assertNotIn(rh.DRAFT_KEY, context.user_data)
        self.assertFalse(groups.get_group_detail(self.db, self.gid, self.admin["id"])["order_set"])


class StartHandlerTests(RotationHandlerTestCase):
    async def test_preview_then_confirm_starts_and_notifies(self):
        self.join(self.bola)
        self.join(self.chidi)
        latecomer = users.get_or_create_user(self.db, 4, "Late Comer")
        groups.request_to_join(self.db, latecomer["id"], self.group["invite_code"])
        rotation.draw_order(self.db, self.admin["id"], self.gid)

        preview = callback_update(self.admin_tg, f"strt:{self.gid}")
        await rh.start_preview_callback(preview, self.ctx())
        text, callbacks = self.edited(preview)
        self.assertIn("Each round pays out: ₦15,000", text)
        self.assertIn("Rounds: 3", text)
        self.assertEqual(callbacks, [f"strc:{self.gid}", f"grp:{self.gid}"])
        self.assertEqual(groups.get_group_detail(self.db, self.gid, self.admin["id"])["group"]["status"], "forming")

        confirm, context = callback_update(self.admin_tg, f"strc:{self.gid}"), self.ctx()
        await rh.start_confirm_callback(confirm, context)
        self.assertEqual(groups.get_group_detail(self.db, self.gid, self.admin["id"])["group"]["status"], "active")
        self.assertIn("← current", self.edited(confirm)[0])

        sent = {c.kwargs["chat_id"]: c.kwargs["text"] for c in context.bot.send_message.await_args_list}
        self.assertEqual(sorted(sent), [2, 3, 4])
        self.assertIn("has started", sent[2])
        self.assertIn("You collect in round", sent[3])
        self.assertIn("was closed", sent[4])

    async def test_start_needs_an_order_and_an_admin(self):
        self.join(self.bola)
        update = callback_update(self.admin_tg, f"strt:{self.gid}")
        await rh.start_preview_callback(update, self.ctx())
        self.assertIn("Set the payout order first", self.alert_text(update))

        rotation.draw_order(self.db, self.admin["id"], self.gid)
        update, context = callback_update(self.bola_tg, f"strc:{self.gid}"), self.ctx()
        await rh.start_confirm_callback(update, context)
        self.assertIn("Only the group admin", self.alert_text(update))
        self.assertEqual(groups.get_group_detail(self.db, self.gid, self.admin["id"])["group"]["status"], "forming")
        context.bot.send_message.assert_not_awaited()


class ScheduleHandlerTests(RotationHandlerTestCase):
    async def test_schedule_before_and_after_start(self):
        self.join(self.bola)
        before = callback_update(self.bola_tg, f"sch:{self.gid}")
        await rh.schedule_callback(before, self.ctx())
        self.assertIn("not been set", self.edited(before)[0])

        rotation.draw_order(self.db, self.admin["id"], self.gid)
        mid = callback_update(self.bola_tg, f"sch:{self.gid}")
        await rh.schedule_callback(mid, self.ctx())
        self.assertIn("Payout order (random draw)", self.edited(mid)[0])

        rotation.start_group(self.db, self.admin["id"], self.gid)
        after = callback_update(self.bola_tg, f"sch:{self.gid}")
        await rh.schedule_callback(after, self.ctx())
        text, callbacks = self.edited(after)
        self.assertIn("1. ", text)
        self.assertIn("← current", text)
        self.assertEqual(callbacks, [f"grp:{self.gid}"])

    async def test_outsider_cannot_open_schedule(self):
        update = callback_update(tg_user(77, "Outsider"), f"sch:{self.gid}")
        await rh.schedule_callback(update, self.ctx())
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("not a member", self.alert_text(update))


class OrderResetNoticeTests(RotationHandlerTestCase):
    async def test_admin_is_told_when_approving_clears_the_order(self):
        self.join(self.bola)
        rotation.draw_order(self.db, self.admin["id"], self.gid)
        pending = groups.request_to_join(self.db, self.chidi["id"], self.group["invite_code"])["member"]
        update = callback_update(self.admin_tg, f"jr:{pending['id']}:y")
        await gh.join_decision(update, self.ctx())
        self.assertIn("payout order was cleared", self.edited(update)[0])

    async def test_admin_is_told_when_removing_clears_the_order(self):
        member = self.join(self.bola)
        rotation.draw_order(self.db, self.admin["id"], self.gid)
        update = callback_update(self.admin_tg, f"rm:{member['id']}")
        await gh.remove_member_callback(update, self.ctx())
        self.assertIn("payout order was cleared", self.alert_text(update))


# ------------------------------------------------------------------ Sprint 3
class PaymentHandlerTestCase(RotationHandlerTestCase):
    """A started group: admin (tg 1), Bola (tg 2), Chidi (tg 3). Round 1 is open."""

    def setUp(self):
        super().setUp()
        self.bola_member = self.join(self.bola)["id"]
        self.chidi_member = self.join(self.chidi)["id"]
        rotation.draw_order(self.db, self.admin["id"], self.gid)
        rotation.start_group(self.db, self.admin["id"], self.gid)

    def report(self, user):
        return csvc.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())["contribution"]["id"]

    def state(self, user):
        view = csvc.round_status(self.db, self.admin["id"], self.gid)
        return next(r["state"] for r in view["rows"] if r["user_id"] == user["id"])


class GroupDetailPaymentTests(PaymentHandlerTestCase):
    async def test_member_sees_pay_and_status_buttons(self):
        text, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertIn("Payments this round: 0 of 3 confirmed", text)
        self.assertIn(f"pay:{self.gid}", callbacks)
        self.assertIn(f"rs:{self.gid}", callbacks)
        self.assertIn(f"sch:{self.gid}", callbacks)

    async def test_pay_button_disappears_once_the_payment_is_waiting_or_confirmed(self):
        self.report(self.bola)
        _, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertNotIn(f"pay:{self.gid}", callbacks)

    async def test_admin_sees_pending_payments_and_record_button(self):
        cid = self.report(self.bola)
        text, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn("Payments waiting for your confirmation: 1", text)
        self.assertIn(f"rc:{cid}", callbacks)  # the admin must open the receipt first
        self.assertNotIn(f"cd:{cid}:y", callbacks)
        self.assertIn(f"recp:{self.gid}", callbacks)

    async def test_members_never_get_admin_payment_buttons(self):
        cid = self.report(self.chidi)
        _, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertNotIn(f"cd:{cid}:y", callbacks)
        self.assertNotIn(f"recp:{self.gid}", callbacks)


class PayCommandTests(PaymentHandlerTestCase):
    async def test_single_running_group_goes_straight_to_the_prompt(self):
        update = message_update(self.bola_tg)
        await ch.pay_command(update, self.ctx())
        call = update.message.reply_text.await_args
        self.assertIn("send a screenshot of your payment receipt", call.args[0])
        self.assertIn("₦5,000", call.args[0])
        self.assertEqual([b.callback_data for b in buttons(call.kwargs["reply_markup"])],
                         [f"payc:{self.gid}", f"grp:{self.gid}"])

    async def test_no_running_group(self):
        update = message_update(tg_user(88, "Nobody"))
        await ch.pay_command(update, self.ctx())
        self.assertIn("not in any group yet", update.message.reply_text.await_args.args[0])

    async def test_several_groups_ask_which_one(self):
        second = groups.create_group(self.db, self.admin["id"], "Office Adashi", 100_000, "monthly", 5,
                                     date.today() + timedelta(days=5))
        member = groups.request_to_join(self.db, self.bola["id"], second["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        rotation.draw_order(self.db, self.admin["id"], second["id"])
        rotation.start_group(self.db, self.admin["id"], second["id"])

        update = message_update(self.bola_tg)
        await ch.pay_command(update, self.ctx())
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(sorted(b.callback_data for b in buttons(markup)),
                         sorted([f"pay:{self.gid}", f"pay:{second['id']}"]))

        tap = callback_update(self.bola_tg, f"pay:{second['id']}")
        await ch.pay_callback(tap, self.ctx())
        self.assertIn("Office Adashi", self.edited(tap)[0])

    async def test_group_that_has_not_started_gives_an_alert(self):
        forming = groups.create_group(self.db, self.admin["id"], "New", 100_000, "daily", 5,
                                      date.today() + timedelta(days=5))
        tap = callback_update(self.admin_tg, f"pay:{forming['id']}")
        await ch.pay_callback(tap, self.ctx())
        self.assertIn("not started", self.alert_text(tap))


class ReceiptFlowTests(PaymentHandlerTestCase):
    async def send_receipt(self, tg, file_id="F-1", unique_id="U-1", context=None):
        context = context or self.ctx()
        state = await rch.receipt_start(callback_update(tg, f"payc:{self.gid}"), context)
        self.assertEqual(state, rch.RECEIPT)
        update = photo_update(tg, file_id, unique_id)
        end = await rch.receipt_received(update, context)
        return end, update, context

    async def test_member_sends_a_receipt_and_the_admin_gets_it_with_buttons(self):
        end, update, context = await self.send_receipt(self.bola_tg, "F-bola", "U-bola")
        self.assertEqual(end, ConversationHandler.END)
        self.assertIn("Receipt received", update.message.reply_text.await_args.args[0])
        sent = context.bot.send_photo.await_args.kwargs
        self.assertEqual((sent["chat_id"], sent["photo"]), (1, "F-bola"))  # the biggest size, to the admin
        self.assertIn("Bola &lt;b&gt;", sent["caption"])  # names are escaped
        self.assertIn("₦5,000", sent["caption"])
        self.assertIn("against your own bank alert", sent["caption"])
        callbacks = [b.callback_data for b in buttons(sent["reply_markup"])]
        self.assertEqual([c[-1] for c in callbacks], ["y", "n"])
        self.assertEqual(self.state(self.bola), "reported")
        self.assertNotIn(rch.DRAFT_KEY, context.user_data)

    async def test_a_pdf_receipt_goes_to_the_admin_as_a_document(self):
        context = self.ctx()
        await rch.receipt_start(callback_update(self.bola_tg, f"payc:{self.gid}"), context)
        await rch.receipt_received(document_update(self.bola_tg, "application/pdf", "PDF-1", "PDFU-1"), context)
        self.assertEqual(context.bot.send_document.await_args.kwargs["document"], "PDF-1")
        context.bot.send_photo.assert_not_awaited()

    async def test_other_files_are_refused_and_the_member_can_try_again(self):
        context = self.ctx()
        await rch.receipt_start(callback_update(self.bola_tg, f"payc:{self.gid}"), context)
        bad = document_update(self.bola_tg, "application/zip")
        self.assertEqual(await rch.receipt_received(bad, context), rch.RECEIPT)
        self.assertIn("photo, an image file or a PDF", bad.message.reply_text.await_args.args[0])
        text_only = message_update(self.bola_tg, "I have paid, trust me")
        self.assertEqual(await rch.receipt_wrong_type(text_only, context), rch.RECEIPT)
        self.assertEqual(self.state(self.bola), "unpaid")
        self.assertEqual(await rch.receipt_received(photo_update(self.bola_tg), context), ConversationHandler.END)
        self.assertEqual(self.state(self.bola), "reported")

    async def test_the_same_image_sent_by_someone_else_is_flagged_to_the_admin(self):
        await self.send_receipt(self.bola_tg, "F-a", "U-shared")
        _, _, context = await self.send_receipt(self.chidi_tg, "F-b", "U-shared")
        caption = context.bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("same image was already sent for round 1 by Bola &lt;b&gt;", caption)

    async def test_reporting_twice_gives_an_alert_and_starts_nothing(self):
        self.report(self.bola)
        update, context = callback_update(self.bola_tg, f"payc:{self.gid}"), self.ctx()
        self.assertEqual(await rch.receipt_start(update, context), ConversationHandler.END)
        self.assertIn("waiting for the admin", self.alert_text(update))
        self.assertNotIn(rch.DRAFT_KEY, context.user_data)

    async def test_the_admins_own_payment_needs_no_receipt(self):
        update, context = callback_update(self.admin_tg, f"payc:{self.gid}"), self.ctx()
        self.assertEqual(await rch.receipt_start(update, context), ConversationHandler.END)
        self.assertIn("Recorded and confirmed", self.edited(update)[0])
        context.bot.send_photo.assert_not_awaited()
        self.assertEqual(self.state(self.admin), "confirmed")

    async def test_cancel_and_expiry(self):
        context = self.ctx()
        await rch.receipt_start(callback_update(self.bola_tg, f"payc:{self.gid}"), context)
        cancel = message_update(self.bola_tg, "/cancel")
        self.assertEqual(await rch.receipt_cancel(cancel, context), ConversationHandler.END)
        self.assertNotIn(rch.DRAFT_KEY, context.user_data)
        late = photo_update(self.bola_tg)
        self.assertEqual(await rch.receipt_received(late, context), ConversationHandler.END)
        self.assertIn("expired", late.message.reply_text.await_args.args[0])
        self.assertEqual(self.state(self.bola), "unpaid")


class ReviewAndDecideHandlerTests(PaymentHandlerTestCase):
    def report_with_receipt(self, user, unique_id=None):
        receipt = fake_receipt()
        if unique_id:
            receipt["unique_id"] = unique_id
        return csvc.report_contribution(self.db, user["id"], self.gid, receipt=receipt)["contribution"]["id"]

    async def test_admin_opens_a_waiting_payment_and_gets_the_receipt_again(self):
        cid = self.report_with_receipt(self.bola)
        update, context = callback_update(self.admin_tg, f"rc:{cid}"), self.ctx()
        await ch.receipt_view_callback(update, context)
        sent = context.bot.send_photo.await_args.kwargs
        self.assertEqual(sent["chat_id"], 1)
        self.assertEqual([b.callback_data for b in buttons(sent["reply_markup"])], [f"cd:{cid}:y", f"cd:{cid}:n"])

    async def test_a_payment_without_a_receipt_is_shown_as_text(self):
        cid = csvc.record_for_member(self.db, self.admin["id"], self.gid, self.bola_member)["contribution"]["id"]
        update, context = callback_update(self.admin_tg, f"rc:{cid}"), self.ctx()
        await ch.receipt_view_callback(update, context)
        context.bot.send_photo.assert_not_awaited()
        self.assertIn("There is no receipt", context.bot.send_message.await_args.kwargs["text"])

    async def test_only_the_admin_can_open_a_receipt(self):
        cid = self.report_with_receipt(self.chidi)
        update, context = callback_update(self.bola_tg, f"rc:{cid}"), self.ctx()
        await ch.receipt_view_callback(update, context)
        self.assertIn("Only the group admin", self.alert_text(update))
        context.bot.send_photo.assert_not_awaited()

    async def test_admin_confirms_and_the_member_is_told(self):
        cid = self.report_with_receipt(self.bola)
        update, context = callback_update(self.admin_tg, f"cd:{cid}:y"), self.ctx()
        await ch.payment_decision(update, context)
        self.assertIn("You confirmed", self.edited(update)[0])
        self.assertIn("was confirmed", context.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.state(self.bola), "confirmed")

    async def test_buttons_under_a_receipt_photo_edit_the_caption_not_the_text(self):
        cid = self.report_with_receipt(self.bola)
        update = callback_update(self.admin_tg, f"cd:{cid}:y")
        update.callback_query.message.photo = (object(),)  # the message the admin tapped carries a photo
        update.callback_query.edit_message_caption = AsyncMock()
        await ch.payment_decision(update, self.ctx())
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("You confirmed", update.callback_query.edit_message_caption.await_args.kwargs["caption"])

    async def test_rejecting_asks_for_a_reason_first_and_changes_nothing_yet(self):
        cid = self.report_with_receipt(self.bola)
        update, context = callback_update(self.admin_tg, f"cd:{cid}:n"), self.ctx()
        await ch.payment_decision(update, context)
        text, callbacks = self.edited(update)
        self.assertIn("Why are you rejecting", text)
        self.assertEqual(callbacks, [f"cr:{cid}:{code}" for code in csvc.REJECT_REASONS] + [f"cv:{cid}"])
        self.assertEqual(self.state(self.bola), "reported")
        context.bot.send_message.assert_not_awaited()

    async def test_picking_a_reason_rejects_and_tells_the_member_why(self):
        cid = self.report_with_receipt(self.bola)
        update, context = callback_update(self.admin_tg, f"cr:{cid}:amt"), self.ctx()
        await ch.payment_reject_callback(update, context)
        self.assertIn(csvc.REJECT_REASONS["amt"], self.edited(update)[0])
        message = context.bot.send_message.await_args.kwargs
        self.assertEqual(message["chat_id"], 2)
        self.assertIn(csvc.REJECT_REASONS["amt"], message["text"])
        self.assertIn("/pay", message["text"])
        self.assertEqual(self.state(self.bola), "rejected")
        self.report(self.bola)  # the member can send a new receipt
        self.assertEqual(self.state(self.bola), "reported")

    async def test_back_from_the_reasons_menu_restores_confirm_and_reject(self):
        cid = self.report_with_receipt(self.bola)
        update = callback_update(self.admin_tg, f"cv:{cid}")
        await ch.review_back_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("says they paid", text)
        self.assertEqual(callbacks, [f"cd:{cid}:y", f"cd:{cid}:n"])

    async def test_unknown_reasons_and_strangers_are_refused(self):
        cid = self.report_with_receipt(self.chidi)
        bad = callback_update(self.admin_tg, f"cr:{cid}:zzz")
        await ch.payment_reject_callback(bad, self.ctx())
        self.assertIn("choose one of the reasons", self.alert_text(bad))
        for data, func in [(f"cd:{cid}:y", ch.payment_decision), (f"cd:{cid}:n", ch.payment_decision),
                           (f"cr:{cid}:amt", ch.payment_reject_callback), (f"cv:{cid}", ch.review_back_callback)]:
            with self.subTest(data=data):
                update, context = callback_update(self.bola_tg, data), self.ctx()
                await func(update, context)
                update.callback_query.edit_message_text.assert_not_awaited()
                self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))
                context.bot.send_message.assert_not_awaited()
        self.assertEqual(self.state(self.chidi), "reported")

    async def test_deciding_twice_gives_an_alert(self):
        cid = self.report_with_receipt(self.bola)
        await ch.payment_decision(callback_update(self.admin_tg, f"cd:{cid}:y"), self.ctx())
        for data in (f"cd:{cid}:n", f"cd:{cid}:y"):
            update = callback_update(self.admin_tg, data)
            await ch.payment_decision(update, self.ctx())
            self.assertIn("already been handled", self.alert_text(update))
        self.assertEqual(self.state(self.bola), "confirmed")


class RoundStatusHandlerTests(PaymentHandlerTestCase):
    async def test_status_shows_everyone_with_marks(self):
        self.report(self.admin)
        self.report(self.bola)
        update = callback_update(self.chidi_tg, f"rs:{self.gid}")
        await ch.round_status_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("Confirmed: 1 of 3 (₦5,000 of ₦15,000)", text)
        self.assertIn("✅ Admin A", text)
        self.assertIn("⏳ Bola &lt;b&gt; (waiting for the admin)", text)
        self.assertIn("⬜ Chidi", text)
        self.assertEqual(callbacks, [f"grp:{self.gid}"])

    async def test_outsider_cannot_open_status(self):
        update = callback_update(tg_user(77, "Outsider"), f"rs:{self.gid}")
        await ch.round_status_callback(update, self.ctx())
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("not a member", self.alert_text(update))


class RecordForMemberHandlerTests(PaymentHandlerTestCase):
    async def test_admin_records_a_cash_payment(self):
        context = self.ctx()
        listing = callback_update(self.admin_tg, f"recp:{self.gid}")
        await ch.record_list_callback(listing, context)
        _, callbacks = self.edited(listing)
        self.assertIn(f"rec:{self.gid}:{self.chidi_member}", callbacks)

        ask = callback_update(self.admin_tg, f"rec:{self.gid}:{self.chidi_member}")
        await ch.record_ask_callback(ask, context)
        text, callbacks = self.edited(ask)
        self.assertIn("Record ₦5,000 from <b>Chidi</b>", text)
        self.assertEqual(callbacks, [f"recy:{self.gid}:{self.chidi_member}", f"recp:{self.gid}"])
        self.assertEqual(self.state(self.chidi), "unpaid")  # nothing recorded yet

        done = callback_update(self.admin_tg, f"recy:{self.gid}:{self.chidi_member}")
        await ch.record_confirm_callback(done, context)
        self.assertEqual(self.state(self.chidi), "confirmed")
        self.assertEqual(context.bot.send_message.await_args.kwargs["chat_id"], 3)
        self.assertIn("recorded your payment", context.bot.send_message.await_args.kwargs["text"])

        again = callback_update(self.admin_tg, f"recy:{self.gid}:{self.chidi_member}")
        await ch.record_confirm_callback(again, self.ctx())
        self.assertIn("already confirmed", self.alert_text(again))

    async def test_a_member_cannot_use_any_record_step(self):
        for data, func in [(f"recp:{self.gid}", ch.record_list_callback),
                           (f"rec:{self.gid}:{self.chidi_member}", ch.record_ask_callback),
                           (f"recy:{self.gid}:{self.chidi_member}", ch.record_confirm_callback)]:
            with self.subTest(data=data):
                update, context = callback_update(self.bola_tg, data), self.ctx()
                await func(update, context)
                self.assertIn("Only the group admin", self.alert_text(update))
                context.bot.send_message.assert_not_awaited()
        self.assertEqual(self.state(self.chidi), "unpaid")

    async def test_nothing_to_record_when_everyone_has_paid(self):
        for user in (self.admin, self.bola, self.chidi):
            csvc.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())
        for member_user in (self.bola, self.chidi):
            cid = next(r["contribution_id"] for r in csvc.round_status(self.db, self.admin["id"], self.gid)["rows"]
                       if r["user_id"] == member_user["id"])
            csvc.decide_contribution(self.db, self.admin["id"], cid, True)
        update = callback_update(self.admin_tg, f"recp:{self.gid}")
        await ch.record_list_callback(update, self.ctx())
        self.assertIn("already confirmed", self.alert_text(update))


# ------------------------------------------------------------------ Sprint 4
class PayoutHandlerTestCase(PaymentHandlerTestCase):
    """Same started group (admin tg 1, Bola tg 2, Chidi tg 3), with a known order:
    Bola collects round 1, Chidi round 2, the admin round 3."""

    def setUp(self):
        # Re-create the group's order so the collectors are known.
        super().setUp()
        with self.db.transaction() as conn:  # undo the random order and rounds from the parent setUp
            conn.execute("DELETE FROM rounds WHERE group_id = ?", (self.gid,))
            conn.execute("UPDATE savings_groups SET status = 'forming', order_method = NULL WHERE id = ?", (self.gid,))
            conn.execute("UPDATE members SET payout_position = NULL WHERE group_id = ?", (self.gid,))
        admin_member = groups.list_members(self.db, self.gid)[0]["member_id"]
        rotation.set_order(self.db, self.admin["id"], self.gid, [self.bola_member, self.chidi_member, admin_member])
        rotation.start_group(self.db, self.admin["id"], self.gid)

    def pay_everyone(self, skip=()):
        for user in (self.admin, self.bola, self.chidi):
            if user["id"] in [x["id"] for x in skip]:
                continue
            cid = csvc.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())
            if not cid["auto_confirmed"]:
                csvc.decide_contribution(self.db, self.admin["id"], cid["contribution"]["id"], True)

    def record(self):
        return psvc.record_payout(self.db, self.admin["id"], self.gid)

    def sent(self, context):
        return {c.kwargs["chat_id"]: c.kwargs for c in context.bot.send_message.await_args_list}


class PayoutButtonsTests(PayoutHandlerTestCase):
    async def test_record_button_appears_only_when_payments_are_confirmed_and_none_wait(self):
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"po:{self.gid}", callbacks)  # nobody has paid yet
        cid = csvc.report_contribution(self.db, self.bola["id"], self.gid, receipt=fake_receipt())["contribution"]["id"]
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"po:{self.gid}", callbacks)  # one is still waiting
        csvc.decide_contribution(self.db, self.admin["id"], cid, True)
        text, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"po:{self.gid}", callbacks)
        _, member_callbacks = self.edited(await self.open_group(self.chidi_tg))
        self.assertNotIn(f"po:{self.gid}", member_callbacks)

    async def test_collector_and_admin_see_the_right_buttons_after_recording(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        text, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertIn(f"pr:{payout_id}:y", callbacks)
        self.assertIn("waiting for them to confirm", text)
        _, other = self.edited(await self.open_group(self.chidi_tg))
        self.assertNotIn(f"pr:{payout_id}:y", other)
        _, admin_callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"pob:{payout_id}", admin_callbacks)
        self.assertIn(f"pov:{payout_id}", admin_callbacks)
        self.assertNotIn(f"po:{self.gid}", admin_callbacks)


class RecordPayoutHandlerTests(PayoutHandlerTestCase):
    async def test_preview_then_record_asks_the_collector(self):
        self.pay_everyone(skip=[self.chidi])
        preview = callback_update(self.admin_tg, f"po:{self.gid}")
        await ph.payout_preview_callback(preview, self.ctx())
        text, callbacks = self.edited(preview)
        self.assertIn("Collector: <b>Bola &lt;b&gt;</b>", text)
        self.assertIn("Payments confirmed: 2 of 3", text)
        self.assertIn("Amount to hand over: <b>₦10,000</b>", text)
        self.assertIn("₦5,000 less than a full pool of ₦15,000", text)
        self.assertEqual(callbacks, [f"poa:{self.gid}", f"poc:{self.gid}", f"grp:{self.gid}"])
        self.assertIsNone(psvc.current_payout(self.db, self.admin["id"], self.gid))

        record, context = callback_update(self.admin_tg, f"poc:{self.gid}"), self.ctx()
        await ph.payout_record_callback(record, context)
        message = self.sent(context)[2]
        self.assertIn("sent you ₦10,000", message["text"])
        self.assertIn("No receipt was attached", message["text"])
        self.assertEqual([b.callback_data[-1] for b in buttons(message["reply_markup"])], ["y", "n"])
        self.assertEqual(psvc.current_payout(self.db, self.admin["id"], self.gid)["status"], "recorded")
        self.assertIn("waiting for them to confirm", self.edited(record)[0])

    async def test_preview_refuses_when_a_payment_is_waiting(self):
        csvc.report_contribution(self.db, self.bola["id"], self.gid, receipt=fake_receipt())
        update = callback_update(self.admin_tg, f"po:{self.gid}")
        await ph.payout_preview_callback(update, self.ctx())
        self.assertIn("still waiting for your confirmation", self.alert_text(update))

    async def test_a_member_cannot_record(self):
        self.pay_everyone()
        for data, func in [(f"po:{self.gid}", ph.payout_preview_callback), (f"poc:{self.gid}", ph.payout_record_callback)]:
            update, context = callback_update(self.bola_tg, data), self.ctx()
            await func(update, context)
            self.assertIn("Only the group admin", self.alert_text(update))
            context.bot.send_message.assert_not_awaited()
        self.assertIsNone(psvc.current_payout(self.db, self.admin["id"], self.gid))


class CollectorResponseTests(PayoutHandlerTestCase):
    async def test_collector_confirms_and_everyone_hears_about_the_next_round(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        update, context = callback_update(self.bola_tg, f"pr:{payout_id}:y"), self.ctx()
        await ph.payout_response_callback(update, context)

        self.assertIn("Your receipt of ₦15,000", self.edited(update)[0])
        sent = self.sent(context)
        self.assertEqual(sorted(sent), [1, 3])  # not the collector, who already sees the answer
        self.assertIn("confirmed receiving ₦15,000", sent[1]["text"])  # the admin gets the extra line
        self.assertIn("Round 2 of 3 is now open", sent[3]["text"])
        self.assertNotIn("confirmed receiving", sent[3]["text"])
        view = csvc.round_status(self.db, self.admin["id"], self.gid)
        self.assertEqual((view["round"]["round_no"], view["collector"]), (2, "Chidi"))

    async def test_collector_says_no_and_the_admin_gets_options(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        update, context = callback_update(self.bola_tg, f"pr:{payout_id}:n"), self.ctx()
        await ph.payout_response_callback(update, context)
        self.assertIn("told the admin", self.edited(update)[0])
        message = self.sent(context)[1]
        self.assertIn("did not receive the payout", message["text"])
        self.assertEqual([b.callback_data for b in buttons(message["reply_markup"])], [f"pob:{payout_id}", f"pov:{payout_id}"])
        text, _ = self.edited(await self.open_group(self.admin_tg))
        self.assertIn("says they did not receive", text)

    async def test_someone_else_cannot_answer_for_the_collector(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        update, context = callback_update(self.chidi_tg, f"pr:{payout_id}:y"), self.ctx()
        await ph.payout_response_callback(update, context)
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("Only the member collecting", self.alert_text(update))
        self.assertEqual(psvc.current_payout(self.db, self.admin["id"], self.gid)["status"], "recorded")
        context.bot.send_message.assert_not_awaited()

    async def test_answering_twice_is_refused(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        await ph.payout_response_callback(callback_update(self.bola_tg, f"pr:{payout_id}:n"), self.ctx())
        again = callback_update(self.bola_tg, f"pr:{payout_id}:y")
        await ph.payout_response_callback(again, self.ctx())
        self.assertIn("already been answered", self.alert_text(again))


class OverrideAndVoidHandlerTests(PayoutHandlerTestCase):
    async def disputed_payout(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        await ph.payout_response_callback(callback_update(self.bola_tg, f"pr:{payout_id}:n"), self.ctx())
        return payout_id

    async def test_admin_marks_received_after_a_confirmation_step(self):
        payout_id = await self.disputed_payout()
        ask = callback_update(self.admin_tg, f"pob:{payout_id}")
        await ph.payout_override_ask_callback(ask, self.ctx())
        text, callbacks = self.edited(ask)
        self.assertIn("confirmed to you in person", text)
        self.assertEqual(callbacks, [f"pobc:{payout_id}", f"grp:{self.gid}"])
        self.assertEqual(psvc.current_payout(self.db, self.admin["id"], self.gid)["status"], "disputed")

        done, context = callback_update(self.admin_tg, f"pobc:{payout_id}"), self.ctx()
        await ph.payout_override_confirm_callback(done, context)
        calls = context.bot.send_message.await_args_list
        to_bola = [c.kwargs["text"] for c in calls if c.kwargs["chat_id"] == 2]
        self.assertTrue(any("marked your payout" in t for t in to_bola))  # the collector is told personally...
        self.assertTrue(any("Round 2 of 3 is now open" in t for t in to_bola))  # ...and hears about the next round
        self.assertTrue(any("Round 2 of 3 is now open" in c.kwargs["text"] for c in calls if c.kwargs["chat_id"] == 3))
        self.assertNotIn(1, [c.kwargs["chat_id"] for c in calls])  # the admin did it and sees the group view
        self.assertEqual(csvc.round_status(self.db, self.admin["id"], self.gid)["round"]["round_no"], 2)

    async def test_admin_voids_and_can_record_again(self):
        payout_id = await self.disputed_payout()
        update, context = callback_update(self.admin_tg, f"pov:{payout_id}"), self.ctx()
        await ph.payout_void_callback(update, context)
        self.assertIn("cancelled the payout record", self.sent(context)[2]["text"])
        self.assertIsNone(psvc.current_payout(self.db, self.admin["id"], self.gid))
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"po:{self.gid}", callbacks)  # the Record payout button is back

    async def test_members_cannot_override_or_void(self):
        payout_id = await self.disputed_payout()
        for data, func in [(f"pob:{payout_id}", ph.payout_override_ask_callback),
                           (f"pobc:{payout_id}", ph.payout_override_confirm_callback),
                           (f"pov:{payout_id}", ph.payout_void_callback)]:
            with self.subTest(data=data):
                update, context = callback_update(self.bola_tg, data), self.ctx()
                await func(update, context)
                self.assertIn("Only the group admin", self.alert_text(update))
                context.bot.send_message.assert_not_awaited()
        self.assertEqual(psvc.current_payout(self.db, self.admin["id"], self.gid)["status"], "disputed")


class FullCycleHandlerTests(PayoutHandlerTestCase):
    async def test_group_completes_when_the_admin_collects_the_last_round(self):
        for collector_tg, collector in ((self.bola_tg, self.bola), (self.chidi_tg, self.chidi)):
            self.pay_everyone()
            payout_id = self.record()["payout"]["id"]
            await ph.payout_response_callback(callback_update(collector_tg, f"pr:{payout_id}:y"), self.ctx())
        self.pay_everyone()  # round 3: the admin collects

        preview = callback_update(self.admin_tg, f"po:{self.gid}")
        await ph.payout_preview_callback(preview, self.ctx())
        self.assertIn("You are the collector", self.edited(preview)[0])

        record, context = callback_update(self.admin_tg, f"poc:{self.gid}"), self.ctx()
        await ph.payout_record_callback(record, context)
        sent = self.sent(context)
        self.assertEqual(sorted(sent), [2, 3])
        self.assertIn("has completed all 3 rounds", sent[2]["text"])
        detail = groups.get_group_detail(self.db, self.gid, self.admin["id"])
        self.assertEqual(detail["group"]["status"], "completed")

        text, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertIn("Completed", text)
        self.assertEqual(callbacks, [f"sch:{self.gid}", f"st:{self.gid}"])
        schedule = callback_update(self.bola_tg, f"sch:{self.gid}")
        await rh.schedule_callback(schedule, self.ctx())
        schedule_text = self.edited(schedule)[0]
        self.assertIn("✅ ₦15,000", schedule_text)
        self.assertEqual(schedule_text.count("✅"), 3)


# ------------------------------------------------------------------ Sprint 5
OLD_START = date(2020, 1, 6)  # long past, so every round is overdue today
OLD_TODAY = date(2020, 1, 1)


def at(day: date, hour: int) -> datetime:
    """A UTC moment that is `hour`:00 local time (UTC+1) on `day`."""
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc) - timedelta(hours=1)


class ReminderHandlerTestCase(RotationHandlerTestCase):
    """A started weekly group 'Old Ajo' (admin tg 1, Bola tg 2, Chidi tg 3) whose rounds were due
    in January 2020. Order: Chidi, Bola, admin. Round 1 (collector Chidi) is open and overdue."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"TZ_OFFSET_HOURS": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.old = groups.create_group(self.db, self.admin["id"], "Old Ajo", 500_000, "weekly", 5, OLD_START, today=OLD_TODAY)
        self.ogid = self.old["id"]
        self.omembers = {}
        for user in (self.bola, self.chidi):
            member = groups.request_to_join(self.db, user["id"], self.old["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
            self.omembers[user["id"]] = member["id"]
        admin_member = next(m["member_id"] for m in groups.list_members(self.db, self.ogid) if m["user_id"] == self.admin["id"])
        self.omembers[self.admin["id"]] = admin_member
        rotation.set_order(self.db, self.admin["id"], self.ogid,
                           [self.omembers[self.chidi["id"]], self.omembers[self.bola["id"]], admin_member])
        rotation.start_group(self.db, self.admin["id"], self.ogid, today=OLD_TODAY)

    def pay(self, user):
        result = csvc.report_contribution(self.db, user["id"], self.ogid, receipt=fake_receipt())
        if not result["auto_confirmed"]:
            csvc.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], True)

    def texts(self, context):
        return [(c.kwargs["chat_id"], c.kwargs["text"], c.kwargs.get("reply_markup"))
                for c in context.bot.send_message.await_args_list]

    async def open_old(self, tg):
        tap = callback_update(tg, f"grp:{self.ogid}")
        await gh.group_detail(tap, self.ctx())
        return tap


class ReminderMessageTests(unittest.TestCase):
    base = {"type": "member", "group_id": 7, "group_name": "Tom & Jerry <Ajo>", "round_no": 2,
            "round_count": 5, "due_date": "2026-11-08", "amount_kobo": 500_000, "days_overdue": 0}

    def message(self, **overrides):
        return rmh.reminder_message({**self.base, **overrides})

    @unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
    def test_each_kind_has_clear_wording_and_a_pay_button(self):
        cases = {
            "before": "is due tomorrow (2026-11-08)",
            "due": "Today is the due date",
            "overdue1": "was due on 2026-11-08 (1 day ago)",
            "overdue3": "was due on 2026-11-08 (3 days ago)",
        }
        for kind, expected in cases.items():
            days = {"overdue1": 1, "overdue3": 3}.get(kind, 0)
            with self.subTest(kind=kind):
                text, markup = self.message(kind=kind, days_overdue=days)
                self.assertIn(expected, text)
                self.assertIn("₦5,000", text)
                self.assertIn("round 2", text)
                self.assertIn("Tom &amp; Jerry &lt;Ajo&gt;", text)  # group names are escaped
                self.assertEqual([b.callback_data for b in buttons(markup)], ["hp:7", "pay:7"])

    @unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
    def test_manual_reminder_mentions_the_admin_and_lateness(self):
        text, _ = self.message(kind="manual")
        self.assertIn("The admin reminds you", text)
        self.assertIn("it is due on 2026-11-08", text)
        text, _ = self.message(kind="manual", days_overdue=2)
        self.assertIn("2 days ago", text)

    @unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
    def test_admin_digest_lists_names_and_links_to_defaulters(self):
        text, markup = self.message(type="admin", kind="admin_overdue1", names=["Ada <x>", "Bola"])
        self.assertIn("2 member(s) are overdue for round 2", text)
        self.assertIn("Ada &lt;x&gt;, Bola", text)
        self.assertEqual([b.callback_data for b in buttons(markup)], ["df:7"])


class SendRemindersTests(ReminderHandlerTestCase):
    async def test_day_before_delivers_to_everyone_with_a_pay_button_and_never_twice(self):
        context = self.ctx()
        count = await rmh.send_reminders(context, self.db, at(OLD_START - timedelta(days=1), 9))
        self.assertEqual(count, 3)
        sent = self.texts(context)
        self.assertEqual(sorted(chat for chat, _, _ in sent), [1, 2, 3])
        for _, text, markup in sent:
            self.assertIn("is due tomorrow", text)
            self.assertEqual([b.callback_data for b in buttons(markup)], [f"hp:{self.ogid}", f"pay:{self.ogid}"])
        again = self.ctx()
        self.assertEqual(await rmh.send_reminders(again, self.db, at(OLD_START - timedelta(days=1), 10)), 0)
        again.bot.send_message.assert_not_awaited()

    async def test_people_who_paid_are_left_alone(self):
        self.pay(self.admin)
        self.pay(self.bola)
        context = self.ctx()
        await rmh.send_reminders(context, self.db, at(OLD_START - timedelta(days=1), 9))
        self.assertEqual([chat for chat, _, _ in self.texts(context)], [3])

    async def test_overdue_day_sends_members_a_warning_and_the_admin_a_digest(self):
        self.pay(self.bola)
        context = self.ctx()
        await rmh.send_reminders(context, self.db, at(OLD_START + timedelta(days=1), 9))
        to_admin = [(t, m) for chat, t, m in self.texts(context) if chat == 1]
        digest = next((t, m) for t, m in to_admin if "are overdue" in t)
        self.assertIn("Admin A, Chidi", digest[0])
        self.assertEqual([b.callback_data for b in buttons(digest[1])], [f"df:{self.ogid}"])
        to_chidi = [t for chat, t, _ in self.texts(context) if chat == 3]
        self.assertTrue(any("was due on 2020-01-06 (1 day ago)" in t for t in to_chidi))
        self.assertNotIn(2, [chat for chat, _, _ in self.texts(context)])  # Bola paid

    async def test_a_blocked_user_does_not_stop_the_others(self):
        from telegram.error import TelegramError
        context = self.ctx()
        context.bot.send_message.side_effect = [TelegramError("blocked"), None, None]
        await rmh.send_reminders(context, self.db, at(OLD_START - timedelta(days=1), 9))
        self.assertEqual(context.bot.send_message.await_count, 3)

    async def test_the_job_swallows_errors_and_logs_them(self):
        class BrokenDb:
            def transaction(self):
                raise RuntimeError("database is locked")
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"db": BrokenDb()}), bot=self.ctx().bot)
        with mock.patch.object(rsvc, "claim_due_reminders", side_effect=RuntimeError("database is locked")):
            with self.assertLogs("bot.handlers.reminders", level="ERROR"):
                await rmh.reminder_job(context)  # must not raise


class OverdueViewTests(ReminderHandlerTestCase):
    async def test_admin_sees_the_overdue_count_and_a_defaulters_button(self):
        self.pay(self.bola)
        text, callbacks = self.edited(await self.open_old(self.admin_tg))
        self.assertIn("⚠️ Overdue: 2", text)  # the admin and Chidi
        self.assertIn(f"df:{self.ogid}", callbacks)

    async def test_members_see_no_overdue_count_and_no_defaulters_button(self):
        text, callbacks = self.edited(await self.open_old(self.bola_tg))
        self.assertNotIn("Overdue", text)
        self.assertNotIn(f"df:{self.ogid}", callbacks)

    async def test_round_status_marks_overdue_only_for_the_admin_and_the_person_concerned(self):
        self.pay(self.bola)
        def status_text(tg):
            return callback_update(tg, f"rs:{self.ogid}")
        admin_view = status_text(self.admin_tg)
        await ch.round_status_callback(admin_view, self.ctx())
        self.assertIn("⚠️ Chidi (overdue)", self.edited(admin_view)[0])
        self.assertIn("✅ Bola", self.edited(admin_view)[0])
        chidi_view = status_text(self.chidi_tg)
        await ch.round_status_callback(chidi_view, self.ctx())
        self.assertIn("⚠️ Chidi (overdue)", self.edited(chidi_view)[0])
        bola_view = status_text(self.bola_tg)
        await ch.round_status_callback(bola_view, self.ctx())
        self.assertNotIn("overdue", self.edited(bola_view)[0])  # Bola paid and cannot see Chidi's flag


class DefaultersViewTests(ReminderHandlerTestCase):
    async def test_admin_sees_overdue_members_and_the_remind_button(self):
        self.pay(self.bola)
        update = callback_update(self.admin_tg, f"df:{self.ogid}")
        await rmh.defaulters_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("Overdue now (round 1, due 2020-01-06):", text)
        self.assertIn("• Chidi:", text)
        self.assertIn("days overdue", text)
        self.assertNotIn("• Bola:", text)
        self.assertIn("Missed in earlier rounds:\nNobody.", text)
        self.assertEqual(callbacks, [f"rmd:{self.ogid}", f"grp:{self.ogid}"])

    async def test_members_cannot_open_the_defaulter_list_or_send_reminders(self):
        for data, func in [(f"df:{self.ogid}", rmh.defaulters_callback), (f"rmd:{self.ogid}", rmh.remind_callback)]:
            update, context = callback_update(self.bola_tg, data), self.ctx()
            await func(update, context)
            self.assertIn("Only the group admin", self.alert_text(update))
            update.callback_query.edit_message_text.assert_not_awaited()
            context.bot.send_message.assert_not_awaited()

    async def test_missed_rounds_stay_on_the_list_after_the_round_closes(self):
        self.pay(self.admin)
        self.pay(self.chidi)  # Bola never pays round 1; Chidi collects it
        record = psvc.record_payout(self.db, self.admin["id"], self.ogid)
        await ph.payout_response_callback(callback_update(self.chidi_tg, f"pr:{record['payout']['id']}:y"), self.ctx())
        update = callback_update(self.admin_tg, f"df:{self.ogid}")
        await rmh.defaulters_callback(update, self.ctx())
        text = self.edited(update)[0]
        self.assertIn("Missed in earlier rounds:\n• Bola &lt;b&gt;: round 1", text)  # names are escaped
        self.assertIn("Overdue now (round 2", text)

    async def test_finished_group_shows_history_and_no_remind_button(self):
        for round_no in range(3):
            for user in (self.admin, self.bola, self.chidi):
                if round_no == 0 and user["id"] == self.bola["id"]:
                    continue
                self.pay_in_current_round(user)
            record = psvc.record_payout(self.db, self.admin["id"], self.ogid)
            if record["advance"] is None:
                psvc.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        update = callback_update(self.admin_tg, f"df:{self.ogid}")
        await rmh.defaulters_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("All rounds are finished.", text)
        self.assertIn("• Bola &lt;b&gt;: round 1", text)
        self.assertEqual(callbacks, [f"grp:{self.ogid}"])

    def pay_in_current_round(self, user):
        result = csvc.report_contribution(self.db, user["id"], self.ogid, receipt=fake_receipt())
        if not result["auto_confirmed"]:
            csvc.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], True)


class RemindButtonTests(ReminderHandlerTestCase):
    async def test_admin_nudges_unpaid_members_once_a_day(self):
        self.pay(self.bola)
        update, context = callback_update(self.admin_tg, f"rmd:{self.ogid}"), self.ctx()
        await rmh.remind_callback(update, context)
        self.assertEqual([chat for chat, _, _ in self.texts(context)], [3])  # only Chidi: not Bola (paid), not the admin
        self.assertIn("The admin reminds you", self.texts(context)[0][1])
        self.assertIn("Reminder sent to 1 member(s).", self.alert_text(update))

        again, context2 = callback_update(self.admin_tg, f"rmd:{self.ogid}"), self.ctx()
        await rmh.remind_callback(again, context2)
        context2.bot.send_message.assert_not_awaited()
        self.assertIn("already reminded today", self.alert_text(again))

    async def test_nobody_to_remind_when_everyone_has_paid(self):
        for user in (self.admin, self.bola, self.chidi):
            self.pay(user)
        update, context = callback_update(self.admin_tg, f"rmd:{self.ogid}"), self.ctx()
        await rmh.remind_callback(update, context)
        self.assertIn("paid or is waiting", self.alert_text(update))
        context.bot.send_message.assert_not_awaited()


class PayExplanationTests(ReminderHandlerTestCase):
    async def test_member_of_a_group_that_has_not_started(self):
        newcomer_tg = tg_user(20, "Newcomer")
        newcomer = users.get_or_create_user(self.db, 20, "Newcomer")
        member = groups.request_to_join(self.db, newcomer["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        update = message_update(newcomer_tg)
        await ch.pay_command(update, self.ctx())
        text = update.message.reply_text.await_args.args[0]
        self.assertIn("Market Ajo has not started yet", text)
        self.assertIn("Start group", text)

    async def test_member_still_waiting_for_approval(self):
        waiting_tg = tg_user(21, "Waiting")
        groups.request_to_join(self.db, users.get_or_create_user(self.db, 21, "Waiting")["id"], self.group["invite_code"])
        update = message_update(waiting_tg)
        await ch.pay_command(update, self.ctx())
        self.assertIn("still waiting for the admin's approval", update.message.reply_text.await_args.args[0])

    @unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
    def test_explanations_for_every_situation(self):
        def g(name, status, mine):
            return {"name": name, "status": status, "my_status": mine}
        why = ch._why_no_running_group
        self.assertIn("not in any group yet", why([]))
        self.assertIn("A, B has not started yet", why([g("A", "forming", "active"), g("B", "forming", "active")]))
        self.assertIn("waiting for the admin's approval", why([g("C", "forming", "pending")]))
        self.assertIn("finished all their rounds", why([g("D", "completed", "active")]))
        self.assertIn("has not started yet", why([g("E", "forming", "active"), g("F", "completed", "active")]))


# ------------------------------------------------------- How to pay (Sprint 5.1)
class HowToPayTests(ReminderHandlerTestCase):
    def set_details(self, text="GTBank, 0123456789, Ada <Okafor>"):
        groups.set_payment_details(self.db, self.admin["id"], self.ogid, text)

    async def test_member_sees_the_details_amount_and_both_buttons(self):
        self.set_details()
        update = callback_update(self.bola_tg, f"hp:{self.ogid}")
        await pdh.how_to_pay_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("GTBank, 0123456789, Ada &lt;Okafor&gt;", text)  # escaped
        self.assertIn("₦5,000", text)
        self.assertIn("Round 1 of 3, due 2020-01-06", text)
        self.assertEqual(callbacks, [f"pay:{self.ogid}", f"grp:{self.ogid}"])

    async def test_without_details_the_member_is_told_to_ask_the_admin(self):
        update = callback_update(self.bola_tg, f"hp:{self.ogid}")
        await pdh.how_to_pay_callback(update, self.ctx())
        text = self.edited(update)[0]
        self.assertIn("has not added payment details yet", text)
        self.assertNotIn("Tip:", text)

    async def test_the_admin_gets_a_tip_instead(self):
        update = callback_update(self.admin_tg, f"hp:{self.ogid}")
        await pdh.how_to_pay_callback(update, self.ctx())
        self.assertIn("Payment details button", self.edited(update)[0])

    async def test_outsiders_and_people_who_already_paid_get_an_alert_not_the_details(self):
        self.set_details()
        outsider = callback_update(tg_user(77, "Outsider"), f"hp:{self.ogid}")
        await pdh.how_to_pay_callback(outsider, self.ctx())
        outsider.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("not a member", self.alert_text(outsider))
        self.pay(self.bola)
        paid = callback_update(self.bola_tg, f"hp:{self.ogid}")
        await pdh.how_to_pay_callback(paid, self.ctx())
        paid.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("already confirmed", self.alert_text(paid))

    async def test_group_view_shows_how_to_pay_next_to_i_have_paid_only_to_those_who_owe(self):
        _, owes = self.edited(await self.open_old(self.bola_tg))
        self.assertEqual([c for c in owes if c.startswith(("hp:", "pay:"))], [f"hp:{self.ogid}", f"pay:{self.ogid}"])
        self.pay(self.bola)
        _, paid = self.edited(await self.open_old(self.bola_tg))
        self.assertEqual([c for c in paid if c.startswith(("hp:", "pay:"))], [])

    async def test_manual_reminder_carries_the_how_to_pay_button(self):
        update, context = callback_update(self.admin_tg, f"rmd:{self.ogid}"), self.ctx()
        await rmh.remind_callback(update, context)
        _, _, markup = self.texts(context)[0]
        self.assertEqual([b.callback_data for b in buttons(markup)], [f"hp:{self.ogid}", f"pay:{self.ogid}"])


class PaymentDetailsFlowTests(ReminderHandlerTestCase):
    async def start_flow(self, tg=None):
        context = self.ctx()
        update = callback_update(tg or self.admin_tg, f"pd:{self.ogid}")
        update.callback_query.message.reply_text = AsyncMock()
        state = await pdh.details_start(update, context)
        return state, update, context

    async def test_admin_button_label_changes_once_details_exist(self):
        _, callbacks = self.edited(await self.open_old(self.admin_tg))
        self.assertIn(f"pd:{self.ogid}", callbacks)
        tap = await self.open_old(self.admin_tg)
        self.assertIn("Add payment details", [b.text for b in buttons(tap.callback_query.edit_message_text.await_args.kwargs["reply_markup"])][-1])
        groups.set_payment_details(self.db, self.admin["id"], self.ogid, "Cash to Ada")
        tap = await self.open_old(self.admin_tg)
        labels = [b.text for b in buttons(tap.callback_query.edit_message_text.await_args.kwargs["reply_markup"])]
        self.assertIn("💳 Payment details", labels)

    async def test_members_do_not_get_the_admin_button(self):
        _, callbacks = self.edited(await self.open_old(self.bola_tg))
        self.assertNotIn(f"pd:{self.ogid}", callbacks)

    async def test_full_flow_saves_the_details(self):
        state, update, context = await self.start_flow()
        self.assertEqual(state, pdh.DETAILS)
        self.assertIn("No details are saved yet", update.callback_query.message.reply_text.await_args.args[0])
        reply = message_update(self.admin_tg, "  GTBank 0123456789 Ada  ")
        self.assertEqual(await pdh.details_received(reply, context), ConversationHandler.END)
        self.assertIn("Saved", reply.message.reply_text.await_args.args[0])
        saved = groups.get_group_detail(self.db, self.ogid, self.admin["id"])["group"]["payment_details"]
        self.assertEqual(saved, "GTBank 0123456789 Ada")
        self.assertNotIn(pdh.DRAFT_KEY, context.user_data)

    async def test_current_details_are_shown_when_editing_and_clear_removes_them(self):
        groups.set_payment_details(self.db, self.admin["id"], self.ogid, "Old details")
        state, update, context = await self.start_flow()
        self.assertIn("Old details", update.callback_query.message.reply_text.await_args.args[0])
        reply = message_update(self.admin_tg, "clear")
        await pdh.details_received(reply, context)
        self.assertIn("removed", reply.message.reply_text.await_args.args[0])
        self.assertIsNone(groups.get_group_detail(self.db, self.ogid, self.admin["id"])["group"]["payment_details"])

    async def test_too_long_text_asks_again_instead_of_ending(self):
        _, _, context = await self.start_flow()
        reply = message_update(self.admin_tg, "x" * 400)
        self.assertEqual(await pdh.details_received(reply, context), pdh.DETAILS)
        self.assertIn("under 300 characters", reply.message.reply_text.await_args.args[0])
        self.assertEqual(context.user_data[pdh.DRAFT_KEY], self.ogid)

    async def test_a_member_cannot_start_the_flow(self):
        state, update, context = await self.start_flow(self.bola_tg)
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("Only the group admin", self.alert_text(update))
        self.assertNotIn(pdh.DRAFT_KEY, context.user_data)

    async def test_cancel_changes_nothing(self):
        groups.set_payment_details(self.db, self.admin["id"], self.ogid, "Keep me")
        _, _, context = await self.start_flow()
        update = message_update(self.admin_tg, "/cancel")
        self.assertEqual(await pdh.details_cancel(update, context), ConversationHandler.END)
        self.assertEqual(groups.get_group_detail(self.db, self.ogid, self.admin["id"])["group"]["payment_details"], "Keep me")

    async def test_an_expired_form_is_refused(self):
        reply = message_update(self.admin_tg, "Some details")
        self.assertEqual(await pdh.details_received(reply, self.ctx()), ConversationHandler.END)
        self.assertIn("expired", reply.message.reply_text.await_args.args[0])


# ------------------------------------------------------------------ Sprint 6
class Sprint6HandlerTestCase(PayoutHandlerTestCase):
    def finish_round(self, skip=()):
        self.pay_everyone(skip=skip)
        record = self.record()
        if record["advance"] is None:
            psvc.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)

    def finish_group(self):
        for _ in range(3):
            self.finish_round()


class StatementHandlerTests(Sprint6HandlerTestCase):
    async def test_member_sees_what_they_paid_and_still_owe(self):
        self.pay_everyone(skip=[self.chidi, self.admin])  # only Bola has paid
        update = callback_update(self.bola_tg, f"st:{self.gid}")
        await sth.statement_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("Market Ajo</b>: your statement", text)
        self.assertIn("Paid so far: ₦5,000 of ₦5,000 due", text)
        self.assertIn("Still to come in later rounds: ₦10,000", text)
        self.assertIn("Round 1", text)
        self.assertIn("✅ paid (receipt checked) · you collect", text)
        self.assertIn("You collect in round 1", text)
        self.assertNotIn("Chidi", text)  # a statement is private to the member
        self.assertEqual(callbacks, [f"grp:{self.gid}"])

    async def test_after_collecting_the_statement_says_so(self):
        self.finish_round()
        update = callback_update(self.bola_tg, f"st:{self.gid}")
        await sth.statement_callback(update, self.ctx())
        text = self.edited(update)[0]
        self.assertIn("Collected so far: ₦15,000", text)
        self.assertIn("you collected ₦15,000", text)
        self.assertNotIn("You collect in round", text)

    async def test_a_missed_round_is_shown(self):
        self.finish_round(skip=[self.chidi])
        update = callback_update(self.chidi_tg, f"st:{self.gid}")
        await sth.statement_callback(update, self.ctx())
        text = self.edited(update)[0]
        self.assertIn("⚠️ missed", text)
        self.assertIn("Owed now: <b>₦10,000</b>", text)

    @unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
    def test_every_state_has_its_own_wording(self):
        base = {"round_no": 2, "due_date": "2026-11-08", "source": None, "note": None, "is_collector": False,
                "received_kobo": None, "overdue": False, "days_overdue": 0}
        cases = [
            ({"state": "unpaid", "overdue": True, "days_overdue": 3}, "⚠️ overdue by 3 days"),
            ({"state": "unpaid", "overdue": True, "days_overdue": 1}, "overdue by 1 day"),
            ({"state": "unpaid"}, "⬜ not paid yet"),
            ({"state": "rejected", "note": "Unclear <image>"}, "❌ not confirmed: Unclear &lt;image&gt;"),
            ({"state": "reported"}, "⏳ waiting for the admin"),
            ({"state": "confirmed", "source": "admin"}, "✅ paid (recorded by the admin)"),
            ({"state": "upcoming", "is_collector": True}, "upcoming · you collect"),
        ]
        for extra, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(expected, sth._row_text({**base, **extra}))

    async def test_outsiders_and_unstarted_groups_get_an_alert(self):
        outsider = callback_update(tg_user(77, "Outsider"), f"st:{self.gid}")
        await sth.statement_callback(outsider, self.ctx())
        self.assertIn("not a member", self.alert_text(outsider))
        forming = groups.create_group(self.db, self.admin["id"], "New", 100_000, "daily", 5, date.today() + timedelta(days=5))
        update = callback_update(self.admin_tg, f"st:{forming['id']}")
        await sth.statement_callback(update, self.ctx())
        self.assertIn("not started", self.alert_text(update))

    async def test_the_group_view_offers_the_statement_only_once_the_group_has_started(self):
        _, callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertIn(f"st:{self.gid}", callbacks)
        forming = groups.create_group(self.db, self.admin["id"], "New", 100_000, "daily", 5, date.today() + timedelta(days=5))
        tap = callback_update(self.admin_tg, f"grp:{forming['id']}")
        await gh.group_detail(tap, self.ctx())
        self.assertNotIn(f"st:{forming['id']}", self.edited(tap)[1])


class ReportHandlerTests(Sprint6HandlerTestCase):
    async def test_the_admin_gets_a_menu(self):
        update = callback_update(self.admin_tg, f"rp:{self.gid}")
        await rph.report_menu_callback(update, self.ctx())
        self.assertEqual(self.edited(update)[1],
                         [f"rpt:{self.gid}:chat", f"rpt:{self.gid}:csv", f"rpt:{self.gid}:pdf", f"grp:{self.gid}"])

    async def test_the_chat_summary(self):
        self.finish_round()
        self.pay_everyone(skip=[self.chidi])
        update = callback_update(self.admin_tg, f"rpt:{self.gid}:chat")
        await rph.report_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("Collected from members: ₦25,000", text)
        self.assertIn("Paid out to collectors: ₦15,000", text)
        self.assertIn("Still held: ₦10,000", text)
        self.assertIn("Rounds closed: 1 of 3", text)
        self.assertIn("3/3 paid · closed · paid out ₦15,000", text)
        self.assertIn("Nobody has missed a round", text)
        self.assertEqual(callbacks, [f"rp:{self.gid}"])

    async def test_a_missed_round_appears_in_the_summary(self):
        self.finish_round(skip=[self.chidi])
        update = callback_update(self.admin_tg, f"rpt:{self.gid}:chat")
        await rph.report_callback(update, self.ctx())
        self.assertIn("Missed a round: Chidi (round 1)", self.edited(update)[0])

    async def test_csv_and_pdf_files_are_sent_to_the_admin(self):
        self.finish_round()
        for kind, magic in (("csv", b"\xef\xbb\xbfRound"), ("pdf", b"%PDF-1.4")):
            with self.subTest(kind=kind):
                update, context = callback_update(self.admin_tg, f"rpt:{self.gid}:{kind}"), self.ctx()
                await rph.report_callback(update, context)
                sent = context.bot.send_document.await_args.kwargs
                self.assertEqual(sent["chat_id"], 1)
                self.assertTrue(sent["filename"].startswith("report-market-ajo-") and sent["filename"].endswith(f".{kind}"))
                self.assertTrue(sent["document"].getvalue().startswith(magic))
                self.assertIn("Report sent", self.alert_text(update))

    async def test_members_cannot_get_reports(self):
        for data, func in [(f"rp:{self.gid}", rph.report_menu_callback), (f"rpt:{self.gid}:csv", rph.report_callback),
                           (f"rpt:{self.gid}:chat", rph.report_callback)]:
            with self.subTest(data=data):
                update, context = callback_update(self.bola_tg, data), self.ctx()
                await func(update, context)
                self.assertIn("Only the group admin", self.alert_text(update))
                context.bot.send_document.assert_not_awaited()

    async def test_the_admin_sees_the_reports_button(self):
        _, admin_callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"rp:{self.gid}", admin_callbacks)
        _, member_callbacks = self.edited(await self.open_group(self.bola_tg))
        self.assertNotIn(f"rp:{self.gid}", member_callbacks)


class CorrectionHandlerTests(Sprint6HandlerTestCase):
    def confirmed_id(self, user):
        view = csvc.round_status(self.db, self.admin["id"], self.gid)
        return next(r["contribution_id"] for r in view["rows"] if r["user_id"] == user["id"])

    async def test_the_admin_picks_a_confirmed_payment(self):
        self.pay_everyone(skip=[self.chidi])
        update = callback_update(self.admin_tg, f"cx:{self.gid}")
        await corh.correction_list_callback(update, self.ctx())
        text, callbacks = self.edited(update)
        self.assertIn("whose confirmed payment should be undone", text)
        self.assertEqual(sorted(callbacks[:-1]), sorted([f"cxs:{self.confirmed_id(self.bola)}", f"cxs:{self.confirmed_id(self.admin)}"]))
        self.assertEqual(callbacks[-1], f"grp:{self.gid}")  # Back comes last

    async def test_nothing_to_correct_and_blocked_by_a_payout(self):
        update = callback_update(self.admin_tg, f"cx:{self.gid}")
        await corh.correction_list_callback(update, self.ctx())
        self.assertIn("no confirmed payments", self.alert_text(update))
        self.pay_everyone()
        self.record()
        blocked = callback_update(self.admin_tg, f"cx:{self.gid}")
        await corh.correction_list_callback(blocked, self.ctx())
        self.assertIn("payout has already been recorded", self.alert_text(blocked))

    async def test_full_flow_with_a_reason_the_member_can_read(self):
        self.pay_everyone(skip=[self.chidi])
        cid, context = self.confirmed_id(self.bola), self.ctx()
        start = callback_update(self.admin_tg, f"cxs:{cid}")
        start.callback_query.message.reply_text = AsyncMock()
        self.assertEqual(await corh.correction_start(start, context), corh.REASON)
        self.assertIn("Why are you undoing Bola &lt;b&gt;" .replace("&lt;b&gt;", "<b>"), start.callback_query.message.reply_text.await_args.args[0])

        too_short = message_update(self.admin_tg, "no")
        self.assertEqual(await corh.correction_received(too_short, context), corh.REASON)
        self.assertIn("reason of 3 to 200", too_short.message.reply_text.await_args.args[0])
        self.assertEqual(self.state(self.bola), "confirmed")

        good = message_update(self.admin_tg, "Confirmed the wrong person <by mistake>")
        self.assertEqual(await corh.correction_received(good, context), ConversationHandler.END)
        self.assertEqual(self.state(self.bola), "rejected")
        told = context.bot.send_message.await_args.kwargs
        self.assertEqual(told["chat_id"], 2)
        self.assertIn("Confirmed the wrong person &lt;by mistake&gt;", told["text"])  # escaped
        self.assertIn("/pay", told["text"])
        self.assertNotIn(corh.DRAFT_KEY, context.user_data)

    async def test_members_cannot_start_a_correction_and_cancel_works(self):
        self.pay_everyone(skip=[self.chidi])
        cid = self.confirmed_id(self.bola)
        blocked = callback_update(self.bola_tg, f"cxs:{cid}")
        blocked.callback_query.message.reply_text = AsyncMock()
        context = self.ctx()
        self.assertEqual(await corh.correction_start(blocked, context), ConversationHandler.END)
        self.assertIn("Only the group admin", self.alert_text(blocked))
        self.assertNotIn(corh.DRAFT_KEY, context.user_data)
        context.user_data[corh.DRAFT_KEY] = cid
        self.assertEqual(await corh.correction_cancel(message_update(self.admin_tg, "/cancel"), context), ConversationHandler.END)
        self.assertEqual(self.state(self.bola), "confirmed")
        late = message_update(self.admin_tg, "A perfectly good reason")
        self.assertEqual(await corh.correction_received(late, context), ConversationHandler.END)
        self.assertIn("expired", late.message.reply_text.await_args.args[0])

    async def test_the_group_view_offers_corrections_only_when_possible(self):
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"cx:{self.gid}", callbacks)  # nothing confirmed yet
        self.pay_everyone(skip=[self.chidi])
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"cx:{self.gid}", callbacks)
        _, member = self.edited(await self.open_group(self.bola_tg))
        self.assertNotIn(f"cx:{self.gid}", member)


class CycleHandlerTests(Sprint6HandlerTestCase):
    async def start(self, tg=None, context=None):
        context = context or self.ctx()
        update = callback_update(tg or self.admin_tg, f"nc:{self.gid}")
        update.callback_query.message.reply_text = AsyncMock()
        return await cyh.cycle_start(update, context), update, context

    async def test_the_button_appears_only_for_the_admin_of_a_completed_group(self):
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"nc:{self.gid}", callbacks)
        self.finish_group()
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertIn(f"nc:{self.gid}", callbacks)
        _, member = self.edited(await self.open_group(self.bola_tg))
        self.assertNotIn(f"nc:{self.gid}", member)

    async def test_full_flow_creates_the_group_and_tells_the_members(self):
        self.finish_group()
        state, _, context = await self.start()
        self.assertEqual(state, cyh.START_DATE)
        bad = message_update(self.admin_tg, "someday")
        self.assertEqual(await cyh.cycle_date_received(bad, context), cyh.START_DATE)
        past = message_update(self.admin_tg, (date.today() - timedelta(days=2)).isoformat())
        self.assertEqual(await cyh.cycle_date_received(past, context), cyh.START_DATE)
        self.assertIn("already passed", past.message.reply_text.await_args.args[0])

        good = message_update(self.admin_tg, (date.today() + timedelta(days=30)).isoformat())
        self.assertEqual(await cyh.cycle_date_received(good, context), ConversationHandler.END)
        reply = good.message.reply_text.await_args
        self.assertIn("Market Ajo (cycle 2)", reply.args[0])
        self.assertIn("with 3 members", reply.args[0])
        self.assertIn("https://t.me/ajo_test_bot?start=join_", reply.args[0])
        told = sorted(c.kwargs["chat_id"] for c in context.bot.send_message.await_args_list)
        self.assertEqual(told, [2, 3])  # the other members, not the admin
        self.assertIn("next cycle", context.bot.send_message.await_args.kwargs["text"])
        new_id = int(reply.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1])
        self.assertEqual(groups.get_group_detail(self.db, new_id, self.bola["id"])["group"]["status"], "forming")

    async def test_it_can_only_be_started_once_and_the_view_then_links_to_it(self):
        self.finish_group()
        _, _, context = await self.start()
        await cyh.cycle_date_received(message_update(self.admin_tg, (date.today() + timedelta(days=30)).isoformat()), context)
        state, update, _ = await self.start()
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("already been started", self.alert_text(update))
        _, callbacks = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"nc:{self.gid}", callbacks)
        self.assertTrue(any(c.startswith("grp:") and c != f"grp:{self.gid}" for c in callbacks))

    async def test_refused_for_members_and_unfinished_groups(self):
        state, update, _ = await self.start()
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("only after this one has completed", self.alert_text(update))
        self.finish_group()
        state, update, context = await self.start(self.bola_tg)
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("Only the group admin", self.alert_text(update))
        self.assertNotIn(cyh.DRAFT_KEY, context.user_data)

    async def test_cancel_and_expiry(self):
        self.finish_group()
        _, _, context = await self.start()
        self.assertEqual(await cyh.cycle_cancel(message_update(self.admin_tg, "/cancel"), context), ConversationHandler.END)
        late = message_update(self.admin_tg, (date.today() + timedelta(days=30)).isoformat())
        self.assertEqual(await cyh.cycle_date_received(late, context), ConversationHandler.END)
        self.assertIn("expired", late.message.reply_text.await_args.args[0])


# ------------------------------------------------------- payout receipts
class PayoutReceiptHandlerTests(PayoutHandlerTestCase):
    async def start_attach(self, tg=None, context=None):
        context = context or self.ctx()
        update = callback_update(tg or self.admin_tg, f"poa:{self.gid}")
        return await ph.payout_receipt_start(update, context), update, context

    def payout(self):
        return psvc.current_payout(self.db, self.admin["id"], self.gid)

    async def test_the_preview_offers_a_receipt_unless_the_admin_is_the_collector(self):
        self.pay_everyone()
        preview = callback_update(self.admin_tg, f"po:{self.gid}")
        await ph.payout_preview_callback(preview, self.ctx())
        text, callbacks = self.edited(preview)
        self.assertEqual(callbacks, [f"poa:{self.gid}", f"poc:{self.gid}", f"grp:{self.gid}"])
        self.assertIn("attach a screenshot of your transfer", text)
        for _ in range(2):  # close rounds 1 and 2; the admin collects round 3
            record = self.record()
            psvc.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
            self.pay_everyone()
        own = callback_update(self.admin_tg, f"po:{self.gid}")
        await ph.payout_preview_callback(own, self.ctx())
        self.assertEqual(self.edited(own)[1], [f"poc:{self.gid}", f"grp:{self.gid}"])

    async def test_attaching_a_receipt_records_the_payout_and_sends_it_to_the_collector(self):
        self.pay_everyone()
        state, update, context = await self.start_attach()
        self.assertEqual(state, ph.RECEIPT)
        text, callbacks = self.edited(update)
        self.assertIn("Bola &lt;b&gt;", text)
        self.assertEqual(callbacks, [f"pox:{self.gid}"])
        self.assertIsNone(self.payout())  # nothing recorded until the receipt arrives

        photo = photo_update(self.admin_tg, "PAY-F", "PAY-U")
        self.assertEqual(await ph.payout_receipt_received(photo, context), ConversationHandler.END)
        self.assertIn("Payout recorded", photo.message.reply_text.await_args.args[0])
        sent = context.bot.send_photo.await_args.kwargs
        self.assertEqual((sent["chat_id"], sent["photo"]), (2, "PAY-F"))
        self.assertIn("The payout receipt is attached.", sent["caption"])
        self.assertIn("sent you ₦15,000", sent["caption"])
        self.assertEqual([b.callback_data[-1] for b in buttons(sent["reply_markup"])], ["y", "n"])
        self.assertEqual(self.payout()["status"], "recorded")
        self.assertTrue(self.payout()["has_receipt"])
        self.assertNotIn(ph.DRAFT_KEY, context.user_data)
        context.bot.send_message.assert_not_awaited()

    async def test_a_pdf_goes_to_the_collector_as_a_document(self):
        self.pay_everyone()
        _, _, context = await self.start_attach()
        await ph.payout_receipt_received(document_update(self.admin_tg, "application/pdf", "PDF-P", "PDF-PU"), context)
        self.assertEqual(context.bot.send_document.await_args.kwargs["document"], "PDF-P")

    async def test_wrong_files_are_refused_and_nothing_is_recorded(self):
        self.pay_everyone()
        _, _, context = await self.start_attach()
        bad = document_update(self.admin_tg, "application/zip")
        self.assertEqual(await ph.payout_receipt_received(bad, context), ph.RECEIPT)
        self.assertEqual(await ph.payout_receipt_wrong_type(message_update(self.admin_tg, "done"), context), ph.RECEIPT)
        self.assertIsNone(self.payout())

    async def test_cancelling_records_nothing(self):
        self.pay_everyone()
        _, _, context = await self.start_attach()
        tap = callback_update(self.admin_tg, f"pox:{self.gid}")
        self.assertEqual(await ph.payout_receipt_cancel_callback(tap, context), ConversationHandler.END)
        self.assertNotIn(ph.DRAFT_KEY, context.user_data)
        self.assertIn("Market Ajo", self.edited(tap)[0])  # back on the group view
        _, _, context2 = await self.start_attach()
        self.assertEqual(await ph.payout_receipt_cancel(message_update(self.admin_tg, "/cancel"), context2), ConversationHandler.END)
        late = photo_update(self.admin_tg)
        self.assertEqual(await ph.payout_receipt_received(late, context2), ConversationHandler.END)
        self.assertIn("expired", late.message.reply_text.await_args.args[0])
        self.assertIsNone(self.payout())

    async def test_only_the_admin_can_attach_a_receipt(self):
        self.pay_everyone()
        state, update, context = await self.start_attach(self.bola_tg)
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("Only the group admin", self.alert_text(update))
        self.assertNotIn(ph.DRAFT_KEY, context.user_data)

    async def test_not_while_a_payment_is_still_waiting_for_confirmation(self):
        csvc.report_contribution(self.db, self.chidi["id"], self.gid, receipt=fake_receipt())  # reported, not confirmed
        csvc.report_contribution(self.db, self.admin["id"], self.gid)
        state, update, context = await self.start_attach()
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("still waiting for your confirmation", self.alert_text(update))
        self.assertNotIn(ph.DRAFT_KEY, context.user_data)

    async def test_the_admin_collecting_their_own_round_gets_no_receipt_step(self):
        for _ in range(2):
            self.pay_everyone()
            record = self.record()
            psvc.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        self.pay_everyone()
        state, update, _ = await self.start_attach()
        self.assertEqual(state, ConversationHandler.END)
        self.assertIn("no receipt is needed", self.alert_text(update))

    async def test_recording_without_a_receipt_still_works_and_says_so(self):
        self.pay_everyone()
        update, context = callback_update(self.admin_tg, f"poc:{self.gid}"), self.ctx()
        await ph.payout_record_callback(update, context)
        message = context.bot.send_message.await_args.kwargs
        self.assertIn("No receipt was attached (for example, the money was handed over in cash).", message["text"])
        context.bot.send_photo.assert_not_awaited()
        self.assertFalse(self.payout()["has_receipt"])

    async def test_reusing_the_same_image_for_another_round_is_flagged_to_the_collector(self):
        self.pay_everyone()
        _, _, context = await self.start_attach()
        await ph.payout_receipt_received(photo_update(self.admin_tg, "SAME-F", "SAME-U"), context)
        await ph.payout_response_callback(callback_update(self.bola_tg, f"pr:{self.payout()['payout_id']}:y"), self.ctx())
        self.pay_everyone()
        _, _, context2 = await self.start_attach()
        await ph.payout_receipt_received(photo_update(self.admin_tg, "SAME-F2", "SAME-U"), context2)
        caption = context2.bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("already used for the round 1 payout", caption)

    async def test_only_the_admin_and_the_collector_get_the_view_button_and_the_receipt(self):
        self.pay_everyone()
        _, _, context = await self.start_attach()
        await ph.payout_receipt_received(photo_update(self.admin_tg, "VIEW-F", "VIEW-U"), context)
        payout_id = self.payout()["payout_id"]
        _, admin_buttons = self.edited(await self.open_group(self.admin_tg))
        _, collector_buttons = self.edited(await self.open_group(self.bola_tg))
        _, other_buttons = self.edited(await self.open_group(self.chidi_tg))
        self.assertIn(f"pv:{payout_id}", admin_buttons)
        self.assertIn(f"pv:{payout_id}", collector_buttons)
        self.assertNotIn(f"pv:{payout_id}", other_buttons)

        for tg, expected_chat in ((self.admin_tg, 1), (self.bola_tg, 2)):
            update, ctx = callback_update(tg, f"pv:{payout_id}"), self.ctx()
            await ph.payout_receipt_view_callback(update, ctx)
            sent = ctx.bot.send_photo.await_args.kwargs
            self.assertEqual((sent["chat_id"], sent["photo"]), (expected_chat, "VIEW-F"))
            self.assertIn("₦15,000", sent["caption"])
        stranger, ctx = callback_update(self.chidi_tg, f"pv:{payout_id}"), self.ctx()
        await ph.payout_receipt_view_callback(stranger, ctx)
        self.assertIn("Only the group admin and the member collecting", self.alert_text(stranger))
        ctx.bot.send_photo.assert_not_awaited()

    async def test_no_view_button_and_a_friendly_alert_when_there_is_no_receipt(self):
        self.pay_everyone()
        payout_id = self.record()["payout"]["id"]
        _, buttons_seen = self.edited(await self.open_group(self.admin_tg))
        self.assertNotIn(f"pv:{payout_id}", buttons_seen)
        update = callback_update(self.admin_tg, f"pv:{payout_id}")
        await ph.payout_receipt_view_callback(update, self.ctx())
        self.assertIn("No receipt was attached", self.alert_text(update))

    async def test_answering_under_the_receipt_photo_edits_the_caption(self):
        self.pay_everyone()
        payout_id = psvc.record_payout(self.db, self.admin["id"], self.gid, receipt=fake_receipt())["payout"]["id"]
        update = callback_update(self.bola_tg, f"pr:{payout_id}:y")
        update.callback_query.message.photo = (object(),)
        update.callback_query.edit_message_caption = AsyncMock()
        await ph.payout_response_callback(update, self.ctx())
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("Your receipt of ₦15,000", update.callback_query.edit_message_caption.await_args.kwargs["caption"])


@unittest.skipUnless(HAVE_PTB, "python-telegram-bot is not installed")
class ErrorMessageTests(unittest.IsolatedAsyncioTestCase):
    def test_users_see_a_plain_message_by_default(self):
        with mock.patch.dict(os.environ, {"DEBUG_ERRORS": ""}):
            self.assertEqual(app_module.error_message(ValueError("secret detail")), "Sorry, something went wrong. Please try again.")

    def test_in_debug_mode_the_error_is_named(self):
        for value in ("1", "true", "YES", "on"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"DEBUG_ERRORS": value}):
                text = app_module.error_message(ValueError("no such column: source"))
                self.assertIn("[debug] ValueError: no such column: source", text)
                self.assertTrue(text.startswith("Sorry, something went wrong."))

    def test_long_messages_are_cut_and_a_missing_error_is_fine(self):
        with mock.patch.dict(os.environ, {"DEBUG_ERRORS": "1"}):
            self.assertLessEqual(len(app_module.error_message(RuntimeError("x" * 1000))), 400)
            self.assertNotIn("[debug]", app_module.error_message(None))

    async def test_the_handler_replies_and_logs_the_full_traceback(self):
        update = mock.MagicMock(spec=Update)
        update.effective_message = mock.MagicMock()
        update.effective_message.reply_text = AsyncMock()
        context = SimpleNamespace(error=ValueError("boom"))
        with mock.patch.dict(os.environ, {"DEBUG_ERRORS": "1"}), self.assertLogs("bot.app", level="ERROR") as logs:
            await app_module._on_error(update, context)
        self.assertIn("[debug] ValueError: boom", update.effective_message.reply_text.await_args.args[0])
        self.assertIsNotNone(logs.records[0].exc_info)

    async def test_non_message_updates_are_ignored_quietly(self):
        with self.assertLogs("bot.app", level="ERROR"):
            await app_module._on_error(object(), SimpleNamespace(error=ValueError("x")))


if __name__ == "__main__":
    unittest.main()
