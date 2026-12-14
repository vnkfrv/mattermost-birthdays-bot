"""Тесты бота дней рождения: поддельный Mattermost (tests/fakes.py) + временная SQLite.

Запуск из папки проекта:
    python -m unittest discover -s tests -v
"""
import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import time as _time
import unittest
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

import fakes
from fakes import BOT_ID, SECRET, TEAM, Request, mm

import bot  # noqa: E402
import buttons  # noqa: E402
import common  # noqa: E402
import scheduler  # noqa: E402

fakes.install(common.driver)
buttons.setup(
    render_soon=bot._render_soon_birthdays,
    render_all=bot._render_all_birthdays,
    render_wishlist=bot._render_wishlist_readonly,
    render_mygifts=bot._render_my_gifts,
    get_birthday=common._get_birthday,
    delete_account=bot.delete_account,
    apply_admin_birth=bot.apply_admin_birth,
    register_user=bot.register_user,
)
_ORIG_TIME = {m: (m.now_local, m.today_local) for m in (common, scheduler, bot)}
PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def body(resp):
    return json.loads(resp.text) if resp.text else {}


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mm.reset()
        os.environ["DB_PATH"] = os.path.join(fakes.TMP, f"t{_time.time_ns()}.db")
        common.db_lock = asyncio.Lock()
        common.LOST_RESPONSE_CHECK_SEC = 0
        await common.init_db()
        bot.waiting_for.clear()
        bot._timeout_tasks.clear()
        bot._limit = asyncio.Semaphore(bot.MAX_PARALLEL_EVENTS)
        bot._order_locks.clear()
        bot._tasks.clear()
        buttons._pending_registration.clear()
        buttons._pending_timeout_tasks.clear()
        scheduler._user_locks = defaultdict(asyncio.Lock)
        self.set_now(datetime(2026, 7, 1, 10, 0))

    async def asyncTearDown(self):
        for t in list(bot._timeout_tasks.values()) + list(bot._tasks):
            t.cancel()
        buttons.cancel_all_pending_timeouts()
        await asyncio.sleep(0)
        await common.close_db()
        for m, (n, t) in _ORIG_TIME.items():
            m.now_local, m.today_local = n, t

    # --- время ---------------------------------------------------------------
    def set_now(self, now):
        self.now = now
        for m in _ORIG_TIME:
            m.now_local = lambda: self.now
            m.today_local = lambda: self.now.date()

    def set_day(self, day, hour=10, minute=0, second=0):
        self.set_now(datetime.combine(day, time(hour, minute, second)))

    # --- данные --------------------------------------------------------------
    async def register(self, uid, birth="20.07.1990"):
        created, err = await bot.register_user(uid, common.parse_user_birth(birth))
        self.assertIsNone(err)
        return created

    async def rows(self, sql, *args):
        cur = await common.db.execute(sql, args)
        return [dict(r) for r in await cur.fetchall()]

    async def notices(self, uid, kind):
        return await self.rows(
            "SELECT * FROM birthday_notices WHERE user_id = ? AND notice_type = ? ORDER BY id", uid, kind)

    async def add_gift(self, uid, name="Книга", link=None, qty=1):
        added, _ = await common.add_gift(uid, name, link, qty)
        self.assertTrue(added)
        return (await self.rows("SELECT max(gift_id) AS g FROM gifts"))[0]["g"]

    def world(self):
        """alice, bob (админ канала town), carol; все в town вместе с ботом."""
        mm.add_user("alice", "alice", "Алиса", "Акулова")
        mm.add_user("bob", "bob", "Боб", "Бобров")
        mm.add_user("carol", "carol", "Кэрол", "Кэролова")
        mm.add_channel("town", [BOT_ID, "alice", "bob", "carol"], admins=["bob"])

    # --- кнопки и окна -------------------------------------------------------
    async def menu(self, uid):
        return await buttons._create_post(mm.dm_id(uid), buttons.MENU_INTRO, buttons.menu_attachments())

    async def press(self, action, uid, post_id=None, channel_id=None, token=SECRET, **ctx):
        data = {"user_id": uid, "post_id": post_id, "trigger_id": "trg",
                "channel_id": channel_id or mm.dm_id(uid), "context": {"action": action, **ctx}}
        return await buttons._handle_button(Request(data, token))

    def last_dialog(self):
        self.assertTrue(mm.dialogs, "окно не открылось")
        return mm.dialogs[-1]

    async def submit(self, uid, submission=None, dialog=None, callback=None, state=None,
                     token=None, channel_id=None):
        dialog = dialog or self.last_dialog()
        url_token = parse_qs(urlparse(dialog["url"]).query)["token"][0]
        data = {"callback_id": callback or dialog["dialog"]["callback_id"],
                "state": dialog["dialog"]["state"] if state is None else state,
                "user_id": uid, "channel_id": channel_id or mm.dm_id(uid),
                "submission": submission or {}}
        return await buttons._handle_dialog(Request(data, token or url_token))

    # --- сообщения в вебсокет ------------------------------------------------
    def event(self, uid, text, cid=None, ctype="D", ptype="", props=None):
        post = {"id": f"u{_time.time_ns()}", "user_id": uid, "channel_id": cid or mm.dm_id(uid),
                "message": text, "type": ptype, "props": props or {}}
        return json.dumps({"event": "posted", "data": {
            "post": json.dumps(post), "sender_name": "@" + mm.users.get(uid, {}).get("username", uid),
            "channel_type": ctype}})

    async def say(self, uid, text, **kw):
        await bot.handle_message(self.event(uid, text, **kw))
        await bot._drain_tasks(5)

    def dm_texts(self, uid):
        return mm.texts_in(mm.dm_id(uid))


# =============================================================================
#  Безопасность кнопок и окон
# =============================================================================


class DialogSecurity(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        await self.register("alice")
        await self.register("bob")

    async def test_dialog_url_does_not_carry_button_secret(self):
        # Адрес окна Mattermost отдаёт браузеру — секрета кнопок в нём быть не должно.
        await self.press("add_gift", "alice", await self.menu("alice"))
        url = self.last_dialog()["url"]
        self.assertNotIn(SECRET, url)
        self.assertIn("/dialog?token=", url)

    async def test_dialog_token_does_not_open_buttons(self):
        await self.press("add_gift", "alice", await self.menu("alice"))
        leaked = parse_qs(urlparse(self.last_dialog()["url"]).query)["token"][0]
        resp = await self.press("wishlist", "alice", await self.menu("alice"), token=leaked)
        self.assertEqual(resp.status, 401)

    async def test_forged_dialog_for_another_user_is_rejected(self):
        # Алиса открыла «Удалить меня»; подделка от имени Боба с её state не проходит.
        await self.press("delete_me", "alice", await self.menu("alice"))
        resp = await self.submit("bob")
        self.assertIn("error", body(resp))
        self.assertEqual(len(await self.rows("SELECT 1 FROM users WHERE user_id='bob'")), 1)
        resp = await self.submit("bob", state="")
        self.assertIn("error", body(resp))
        self.assertEqual(len(await self.rows("SELECT 1 FROM users WHERE user_id='bob'")), 1)

    async def test_own_dialog_works(self):
        await self.press("delete_me", "alice", await self.menu("alice"))
        resp = await self.submit("alice")
        self.assertEqual(body(resp), {})
        self.assertEqual(await self.rows("SELECT 1 FROM users WHERE user_id='alice'"), [])

    async def test_state_is_bound_to_the_dialog(self):
        await self.press("add_gift", "alice", await self.menu("alice"))
        resp = await self.submit("alice", callback="delete_me")
        self.assertIn("error", body(resp))
        self.assertEqual(len(await self.rows("SELECT 1 FROM users WHERE user_id='alice'")), 1)

    async def test_state_expires(self):
        await self.press("delete_me", "alice", await self.menu("alice"))
        later = _time.time() + buttons.DIALOG_STATE_TTL_SEC + 60
        with mock.patch.object(buttons.time, "time", return_value=later):
            resp = await self.submit("alice")
        self.assertIn("error", body(resp))
        self.assertEqual(len(await self.rows("SELECT 1 FROM users WHERE user_id='alice'")), 1)

    async def test_bad_bodies_do_not_crash(self):
        for raw in ([1, 2], "строка", ValueError("not json"), {"submission": "x", "state": 5}):
            resp = await buttons._handle_dialog(Request(raw, buttons._DIALOG_TOKEN))
            self.assertEqual(resp.status, 200)
            resp = await buttons._handle_button(Request(raw, SECRET))
            self.assertEqual(resp.status, 200)
        self.assertEqual([p for p in mm.posts.values() if p["channel_id"] == "town"], [])

    async def test_unknown_action_posts_nothing(self):
        await self.press("no_such_action", "alice", channel_id="town")
        self.assertEqual(mm.texts_in("town"), [])


class AdminFlow(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        mm.add_user("eve", "eve", "Ева", "Чужая")  # в команде, но не в town

    async def select_post(self):
        await self.press("admin", "bob", channel_id="town")
        posts = mm.posts_in("town")
        self.assertEqual(len(posts), 1)
        return posts[0]["id"]

    async def test_non_admin_cannot_start(self):
        await self.press("admin", "carol", channel_id="town")
        self.assertEqual(mm.posts_in("town"), [])
        self.assertIn("нет прав", " ".join(self.dm_texts("carol")))

    async def test_forged_target_outside_channel_is_refused(self):
        # Mattermost не сверяет выбранный вариант со списком — подставляем чужой id.
        pid = await self.select_post()
        await self.press("admin_pick_user", "bob", pid, "town", selected_option="eve")
        self.assertEqual(mm.dialogs, [])
        self.assertIn("нет прав", " ".join(self.dm_texts("bob")))

    async def test_full_flow_and_recheck_on_confirm(self):
        pid = await self.select_post()
        await self.press("admin_pick_user", "bob", pid, "town", selected_option="alice")
        resp = await self.submit("bob", {"birth": "05.03.1991"}, channel_id="town")
        self.assertEqual(body(resp), {})
        action = mm.posts[pid]["props"]["attachments"][0]["actions"][0]
        ctx = action["integration"]["context"]
        self.assertEqual(ctx["target_id"], "alice")

        # Алису убрали из канала, пока висело подтверждение — менять нельзя.
        del mm.channels["town"]["members"]["alice"]
        await self.press("admin_birth_confirm", "bob", pid, "town", **{k: v for k, v in ctx.items() if k != "action"})
        self.assertEqual(await self.rows("SELECT 1 FROM users WHERE user_id='alice'"), [])

        mm.join("town", "alice")
        pid = await self.select_post_again()
        await self.press("admin_pick_user", "bob", pid, "town", selected_option="alice")
        await self.submit("bob", {"birth": "05.03.1991"}, channel_id="town")
        ctx = mm.posts[pid]["props"]["attachments"][0]["actions"][0]["integration"]["context"]
        await self.press("admin_birth_confirm", "bob", pid, "town", **{k: v for k, v in ctx.items() if k != "action"})
        row = await self.rows("SELECT user_birth FROM users WHERE user_id='alice'")
        self.assertEqual(row[0]["user_birth"], "1991-03-05 00:00:00")
        self.assertIn("05.03.1991", " ".join(self.dm_texts("alice")))

    async def select_post_again(self):
        before = set(mm.posts)
        await self.press("admin", "bob", channel_id="town")
        new = [p for p in mm.posts if p not in before]
        return new[0]

    async def test_forged_state_for_other_target_is_refused(self):
        pid = await self.select_post()
        await self.press("admin_pick_user", "bob", pid, "town", selected_option="alice")
        dialog = self.last_dialog()
        payload, exp, sig = dialog["dialog"]["state"].rsplit("~", 2)
        forged = f"{pid}|eve|town~{exp}~{sig}"
        resp = await self.submit("bob", {"birth": "05.03.1991"}, state=forged, channel_id="town")
        self.assertIn("error", body(resp))


# =============================================================================
#  Чужой текст в сообщениях бота
# =============================================================================


class Markup(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        await self.register("alice")

    async def test_wishlist_neutralizes_mentions_and_encodes_links(self):
        await self.add_gift("alice", "Книга @channel ![x](http://t.example/p.png)", "https://x.ru/a_(b)")
        text = await buttons._friend_wishlist_text("alice", "Алиса")
        self.assertNotIn("@channel", text)
        self.assertIn("@\u200bchannel", text)
        self.assertIn("(https://x.ru/a_%28b%29)", text)
        self.assertNotIn("![", text)

    async def test_link_cannot_break_out(self):
        for bad in ("https://x.ru/a) @channel (", "javascript:alert(1)", "https://x.ru/\nz",
                    "http://" + "a" * 1000, "ftp://x.ru", "https://"):
            link, err = common.validate_link(bad)
            self.assertIsNone(link, bad)
            self.assertTrue(err)
        self.assertEqual(common.validate_link("  https://x.ru/a?b=1#c  "), ("https://x.ru/a?b=1#c", None))
        self.assertEqual(common.validate_link(""), (None, None))

    async def test_letter_in_channel_is_neutralized(self):
        await buttons._submit_letter("alice", {"letter": "Приходите! @all **торт** ![img](http://t.example/p.png)"})
        text = await buttons._letter_text("alice")
        self.assertNotIn("@all", text)
        self.assertIn("@\u200ball", text)
        self.assertIn("**торт**", text)
        self.assertNotIn("![", text)

    async def test_names_in_channel_lists_are_neutralized(self):
        await common.db.execute("UPDATE users SET user_fullname='@here [x](y)' WHERE user_id='alice'")
        self.set_day(date(2026, 7, 15))
        text = await bot._render_soon_birthdays({"alice"})
        self.assertNotIn("@here", text)
        self.assertIn("@\u200bhere", text)
        text = await bot._render_all_birthdays({"alice"})
        self.assertNotIn("@here", text)

    async def test_long_reply_is_cut_to_fit(self):
        self.assertEqual(common.fit_message("abc"), "abc")
        cut = common.fit_message("я" * 20000)
        self.assertLessEqual(len(cut), common.MESSAGE_MAX)
        self.assertIn("не поместилось", cut)


# =============================================================================
#  Проверки ввода
# =============================================================================


class Validation(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        await self.register("alice")

    def test_validators(self):
        self.assertEqual(common.validate_gift_name("  Книга\n про \tкотов "), ("Книга про котов", None))
        self.assertIsNone(common.validate_gift_name("")[0])
        self.assertIsNone(common.validate_gift_name(123)[0])
        self.assertIsNone(common.validate_gift_name("я" * 301)[0])
        for bad in ("0", "101", "-1", "1e3", "abc", "9" * 40, [1], True, None, ""):
            self.assertIsNone(common.validate_quantity(bad, required=True)[0], bad)
        self.assertEqual(common.validate_quantity("7", True), (7, None))
        self.assertEqual(common.validate_quantity(3, True), (3, None))
        self.assertEqual(common.validate_quantity("", False), (None, None))
        self.assertIsNone(common.validate_letter("я" * 3001)[0])
        self.assertEqual(common.validate_letter(None), ("", None))

    def test_birth_dates(self):
        self.set_day(date(2026, 7, 1))
        ok = {"15.07": "0001-07-15", "29.02": "0004-02-29", "15.07.1990": "1990-07-15",
              "01.07.2026": "2026-07-01", "29.02.2000": "2000-02-29"}
        for raw, want in ok.items():
            self.assertEqual(str(common.parse_user_birth(raw).date()).zfill(10), want, raw)
        for raw in ("02.07.2026", "15.07.2099", "15.07.1899", "15.07.0001", "29.02.2001",
                    "31.02", "45.13", "1.1.1.1", "", "abc"):
            self.assertIsNone(common.parse_user_birth(raw), raw)

    async def test_add_gift_dialog_rejects_bad_types_and_limit(self):
        errors, _ = await buttons._submit_add_gift("alice", {"gift_name": 5, "gift_link": ["x"], "quantity": {}})
        self.assertEqual(set(errors), {"gift_name", "quantity"})
        for i in range(common.GIFTS_PER_USER_MAX):
            await self.add_gift("alice", f"g{i}")
        errors, ok = await buttons._submit_add_gift("alice", {"gift_name": "ещё", "quantity": "1"})
        self.assertIn("gift_name", errors)
        self.assertEqual(len(await self.rows("SELECT 1 FROM gifts")), common.GIFTS_PER_USER_MAX)

    async def test_letter_too_long(self):
        errors, _ = await buttons._submit_letter("alice", {"letter": "я" * 3001})
        self.assertIn("letter", errors)

    async def test_text_dialog_validates_each_step(self):
        await self.say("alice", "add_gift")
        await self.say("alice", "я" * 400)
        self.assertEqual(bot.waiting_for["alice"]["option"], "add_giftname")
        await self.say("alice", "Книга\nпро котов")
        await self.say("alice", "https://x.ru/a b")
        self.assertEqual(bot.waiting_for["alice"]["option"], "add_giftlink")
        await self.say("alice", "https://x.ru/ab")
        await self.say("alice", "100000000000000000000")
        self.assertEqual(bot.waiting_for["alice"]["option"], "gift_quantity")
        await self.say("alice", "2")
        gifts = await self.rows("SELECT gift_name, gift_link, quantity_want FROM gifts")
        self.assertEqual(gifts, [{"gift_name": "Книга про котов", "gift_link": "https://x.ru/ab",
                                  "quantity_want": 2}])


# =============================================================================
#  Гонки
# =============================================================================


class Races(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        await self.register("alice")
        await self.register("bob")

    def donor_sneaks_in(self, gift_id):
        """transaction(), перед которой даритель успевает записаться."""
        orig = common.transaction

        @contextlib.asynccontextmanager
        async def sneaky():
            await common.db.execute("INSERT OR IGNORE INTO gift_donors (gift_id, user_id) VALUES (?, 'bob')",
                                    (gift_id,))
            async with orig() as d:
                yield d
        return mock.patch.object(common, "transaction", sneaky)

    async def test_text_delete_does_not_drop_a_new_donor(self):
        gid = await self.add_gift("alice")
        with self.donor_sneaks_in(gid):
            await self.say("alice", "delete_gift 1")
        self.assertEqual(len(await self.rows("SELECT 1 FROM gifts WHERE gift_id=?", gid)), 1)
        self.assertEqual(len(await self.rows("SELECT 1 FROM gift_donors WHERE gift_id=?", gid)), 1)

    async def test_text_edit_does_not_change_a_claimed_gift(self):
        gid = await self.add_gift("alice", "Книга")
        await self.say("alice", "edit_gift 1")
        await self.say("alice", "Другое")
        await self.say("alice", "нет")
        with self.donor_sneaks_in(gid):
            await self.say("alice", "3")
        self.assertEqual((await self.rows("SELECT gift_name FROM gifts WHERE gift_id=?", gid))[0]["gift_name"],
                         "Книга")
        self.assertIn("даритель", self.dm_texts("alice")[-1])

    async def test_double_registration_is_not_an_error(self):
        mm.add_user("dave", "dave")
        birth = common.parse_user_birth("01.01.1990")
        results = await asyncio.gather(bot.register_user("dave", birth), bot.register_user("dave", birth))
        self.assertEqual(sorted(r[0] for r in results), [False, True])
        self.assertEqual([r[1] for r in results], [None, None])

    async def test_admin_set_while_user_registers(self):
        mm.add_user("dave", "dave")
        orig = bot.run_in_thread

        async def racing(func, *a, **kw):
            if getattr(func, "__name__", "") == "get_user" and a and a[0] == "dave":
                await common.db.execute(
                    "INSERT OR IGNORE INTO users (user_id, user_fullname, user_birth) "
                    "VALUES ('dave', 'dave', '1990-01-01 00:00:00')")
            return await orig(func, *a, **kw)
        with mock.patch.object(bot, "run_in_thread", racing):
            err, norm, is_update = await bot.apply_admin_birth("dave", "1991-02-03 00:00:00")
        self.assertIsNone(err)
        self.assertTrue(is_update)
        self.assertEqual((await self.rows("SELECT user_birth FROM users WHERE user_id='dave'"))[0]["user_birth"],
                         "1991-02-03 00:00:00")

    async def test_cancelled_transaction_is_rolled_back(self):
        async def writer():
            async with common.transaction():
                await common.db.execute(
                    "INSERT INTO users (user_id, user_fullname, user_birth) VALUES ('z', 'z', '2000-01-01')")
                await asyncio.sleep(10)
        t = asyncio.create_task(writer())
        await asyncio.sleep(0.05)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        async with common.transaction():
            await common.db.execute(
                "INSERT INTO users (user_id, user_fullname, user_birth) VALUES ('y', 'y', '2000-01-01')")
        ids = [r["user_id"] for r in await self.rows("SELECT user_id FROM users WHERE user_id IN ('y','z')")]
        self.assertEqual(ids, ["y"])


# =============================================================================
#  События вебсокета
# =============================================================================


class Events(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()

    async def test_secret_is_not_in_access_log(self):
        import aiohttp
        runner = await buttons.start_button_server()
        try:
            with self.assertLogs(level="DEBUG") as cm:
                async with aiohttp.ClientSession() as s:
                    url = f"http://127.0.0.1:{buttons.BUTTON_PORT}/button?token={SECRET}"
                    async with s.post(url, json={"user_id": "alice", "context": {"action": "nope"}}) as r:
                        self.assertEqual(r.status, 200)
        finally:
            await runner.cleanup()
        self.assertNotIn(SECRET, "\n".join(cm.output))

    async def test_handler_survives_library_timeout(self):
        # mattermostdriver оборачивает «получить -> обработать» в wait_for(timeout).
        # Долгая обработка не должна обрываться, когда этот таймаут срабатывает.
        import mattermostdriver.websocket as mmws
        done = []

        async def slow(data, post):
            await asyncio.sleep(0.3)
            done.append(post["message"])

        class FakeWS:
            def __init__(self, msgs):
                self.msgs = list(msgs)

            async def recv(self):
                if self.msgs:
                    return self.msgs.pop(0)
                await asyncio.Event().wait()

            async def pong(self):
                pass

        ws = mmws.Websocket({"timeout": 0.1, "debug": False}, "t")
        ws._alive = True
        with mock.patch.object(bot, "handle_post", slow):
            loop_task = asyncio.create_task(ws._start_loop(FakeWS([self.event("alice", "привет")]),
                                                           bot.handle_message))
            await asyncio.sleep(0.6)
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task
        self.assertEqual(done, ["привет"])

    async def test_order_per_user_and_no_blocking_between_users(self):
        log = []

        async def rec(post, sender, message, channel_id, user_id, post_id):
            log.append(("start", message))
            await asyncio.sleep(0.2 if message == "a1" else 0)
            log.append(("end", message))
        with mock.patch.object(bot, "_process_dm_message", rec):
            for uid, text in (("alice", "a1"), ("alice", "a2"), ("bob", "b1")):
                await bot.handle_message(self.event(uid, text))
            await bot._drain_tasks(5)
        self.assertLess(log.index(("end", "a1")), log.index(("start", "a2")))
        self.assertLess(log.index(("end", "b1")), log.index(("end", "a1")))

    async def test_mentions_and_ignored_posts(self):
        cases = [
            ("alice", "@richard added to the channel by @bob.", "system_add_to_channel", 0),
            ("alice", "@richard2 привет", "", 0),
            ("alice", "пиши на mail@richard.ru", "", 0),
            (BOT_ID, "@richard", "", 0),
            ("alice", "Привет, @Richard.", "", 1),
            ("alice", "@richard", "", 1),
        ]
        for uid, text, ptype, want in cases:
            mm.posts.clear()
            await self.say(uid, text, cid="town", ctype="O", ptype=ptype)
            self.assertEqual(len(mm.posts_in("town")), want, text)
        mm.posts.clear()
        await self.say("alice", "@richard", cid="town", ctype="O", props={"from_bot": "true"})
        self.assertEqual(mm.posts_in("town"), [])

    async def test_channel_type_comes_from_event(self):
        await self.say("alice", "richard")
        self.assertNotIn("get_channel", [c[0] for c in mm.calls])
        self.assertIn("Привет! Это праздничный бот", " ".join(self.dm_texts("alice")))

    async def test_message_text_is_not_logged(self):
        with self.assertLogs("richard-bot", level="DEBUG") as cm:
            common.log.info("маркер")
            await self.say("alice", "секретное слово")
            await self.say("alice", "add_birth 15.07.1990")
        self.assertNotIn("секретное", "\n".join(cm.output))
        self.assertNotIn("15.07.1990", "\n".join(cm.output))


# =============================================================================
#  Планировщик
# =============================================================================


class Scheduler(Base):
    BDAY = date(2026, 7, 20)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world()
        await self.register("alice", "20.07.1990")

    async def run_day(self, day, hour=10, minute=0, second=0):
        self.set_day(day, hour, minute, second)
        return await scheduler.run_daily_birthday_checks()

    def bday_channels(self):
        return [c for c in mm.channels.values() if c["name"].startswith("birthday-")]

    async def test_channel_created_with_active_colleagues_only(self):
        mm.users["carol"]["delete_at"] = 123  # уволена
        mm.add_user("helper", "helper", is_bot=True)
        mm.join("town", "helper")
        errors = await self.run_day(self.BDAY - timedelta(days=3))
        self.assertEqual(errors, 0)
        [ch] = self.bday_channels()
        self.assertEqual(set(ch["members"]), {BOT_ID, "bob"})
        self.assertTrue(ch["members"]["bob"]["scheme_admin"])
        self.assertEqual(len(mm.posts_in(ch["id"])), 1)

    async def test_transient_error_does_not_cancel_the_year(self):
        mm.fail["get_channels_for_user"] = [RuntimeError("сбой")]
        errors = await self.run_day(self.BDAY - timedelta(days=3))
        self.assertGreater(errors, 0)
        self.assertEqual(await self.notices("alice", "week_before"), [])
        mm.fail["get_channel_members"] = [RuntimeError("сбой")]
        await self.run_day(self.BDAY - timedelta(days=3))
        self.assertEqual(await self.notices("alice", "week_before"), [])
        errors = await self.run_day(self.BDAY - timedelta(days=2))
        self.assertEqual(errors, 0)
        self.assertEqual(len(self.bday_channels()), 1)

    async def test_no_channel_for_deactivated_or_left(self):
        mm.users["alice"]["delete_at"] = 1
        await self.run_day(self.BDAY - timedelta(days=3))
        self.assertEqual(self.bday_channels(), [])
        # Вышла из команды: Mattermost убирает её и из каналов команды, а запись
        # участника боту приходит «очищенной» (delete_at = -1).
        mm.users["alice"]["delete_at"] = 0
        mm.teams[TEAM]["alice"]["delete_at"] = 1
        del mm.channels["town"]["members"]["alice"]
        errors = await self.run_day(self.BDAY - timedelta(days=2))
        self.assertEqual(errors, 0)
        self.assertEqual(self.bday_channels(), [])

    def test_team_membership_with_and_without_role_data(self):
        mm.teams[TEAM]["carol"]["delete_at"] = 5
        self.assertTrue(common.is_team_member("alice", TEAM))   # очищенная запись: -1
        self.assertTrue(common.is_team_member("carol", TEAM))   # выход не виден — см. каналы
        mm.sanitize_team = False                                # у бота есть права
        self.assertTrue(common.is_team_member("alice", TEAM))
        self.assertFalse(common.is_team_member("carol", TEAM))
        self.assertFalse(common.is_team_member("nobody", TEAM))

    async def test_lost_response_does_not_duplicate_announcement(self):
        mm.lost = 1
        await self.run_day(self.BDAY - timedelta(days=3))
        await self.run_day(self.BDAY - timedelta(days=2))
        [ch] = self.bday_channels()
        self.assertEqual(len(mm.posts_in(ch["id"])), 1)
        self.assertEqual(len(await self.notices("alice", "week_before")), 1)

    async def test_parallel_checks_post_announcement_once(self):
        self.set_day(self.BDAY - timedelta(days=3))
        await asyncio.gather(scheduler.run_checks_for_user("alice"), scheduler.run_week_before_check())
        [ch] = self.bday_channels()
        self.assertEqual(len(mm.posts_in(ch["id"])), 1)

    async def test_archived_channel_does_not_block_greeting(self):
        await self.run_day(self.BDAY - timedelta(days=3))
        [ch] = self.bday_channels()
        ch["delete_at"] = 1  # кто-то удалил канал вручную
        errors = await self.run_day(self.BDAY)
        self.assertEqual(errors, 0)
        self.assertIn("С днём рождения, Алиса!", " ".join(self.dm_texts("alice")))
        self.assertEqual(len(await self.notices("alice", "channel_deleted")), 1)

    async def test_missed_days_still_warn_and_delete_on_time(self):
        await self.run_day(self.BDAY - timedelta(days=3))
        await self.run_day(self.BDAY)
        [ch] = self.bday_channels()
        # ДР+1 и ДР+2 бот не работал.
        await self.run_day(self.BDAY + timedelta(days=3))
        self.assertIn("27.07.2026", " ".join(mm.texts_in(ch["id"])))
        [da] = await self.notices("alice", "day_after")
        self.assertEqual(da["created_at"][:10], "2026-07-21")
        await self.run_day(self.BDAY + timedelta(days=6))
        self.assertFalse(ch["delete_at"])
        await self.run_day(self.BDAY + timedelta(days=7))
        self.assertTrue(ch["delete_at"])

    async def test_delete_day_does_not_depend_on_seconds(self):
        await self.run_day(self.BDAY - timedelta(days=3))
        await self.run_day(self.BDAY)
        await self.run_day(self.BDAY + timedelta(days=1), second=5)
        [ch] = self.bday_channels()
        await self.run_day(self.BDAY + timedelta(days=7), second=0)
        self.assertTrue(ch["delete_at"])

    async def test_already_deleted_channel_is_not_retried(self):
        await self.run_day(self.BDAY - timedelta(days=3))
        await self.run_day(self.BDAY)
        await self.run_day(self.BDAY + timedelta(days=1))
        [ch] = self.bday_channels()
        ch["delete_at"] = 1
        errors = await self.run_day(self.BDAY + timedelta(days=7))
        self.assertEqual(errors, 0)
        await self.run_day(self.BDAY + timedelta(days=8))
        self.assertEqual([c for c in mm.calls if c[0] == "delete_channel"], [("delete_channel", ch["id"])])

    async def test_channel_of_deleted_account_is_removed_by_fallback(self):
        await self.run_day(self.BDAY - timedelta(days=7))
        [ch] = self.bday_channels()
        await bot.delete_account("alice")
        for k in range(-6, 7):
            await self.run_day(self.BDAY + timedelta(days=k))
        self.assertFalse(ch["delete_at"])
        await self.run_day(self.BDAY + timedelta(days=7))
        self.assertTrue(ch["delete_at"])

    async def test_missed_birthday_still_clears_letter(self):
        await buttons._submit_letter("alice", {"letter": "Торт на кухне"})
        await self.run_day(self.BDAY + timedelta(days=2))  # в сам ДР бот не работал
        [anchor] = await self.notices("alice", "day_of")
        self.assertEqual(anchor["created_at"][:10], "2026-07-20")
        self.assertNotIn("С днём рождения", " ".join(self.dm_texts("alice")))
        await self.run_day(self.BDAY + timedelta(days=6))
        self.assertTrue((await self.rows("SELECT letter_to_others FROM users"))[0]["letter_to_others"])
        await self.run_day(self.BDAY + timedelta(days=7))
        self.assertIsNone((await self.rows("SELECT letter_to_others FROM users"))[0]["letter_to_others"])

    async def test_no_anchor_for_registration_after_birthday(self):
        mm.add_user("dave", "dave")
        self.set_day(self.BDAY + timedelta(days=1))
        await self.register("dave", "20.07.1990")
        await self.run_day(self.BDAY + timedelta(days=2))
        self.assertEqual(await self.notices("dave", "day_of"), [])

    async def test_errors_trigger_retries_until_success(self):
        mm.fail["get_user_teams"] = [RuntimeError("сбой"), RuntimeError("сбой")]
        calls = []
        orig = scheduler.run_daily_birthday_checks

        async def counting():
            calls.append(1)
            return await orig()
        self.set_day(self.BDAY - timedelta(days=3))
        with mock.patch.object(scheduler, "RETRY_EVERY_MIN", 0), \
                mock.patch.object(scheduler, "run_daily_birthday_checks", counting):
            await scheduler._run_day_with_retries()
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.bday_channels()), 1)

    async def test_late_start_runs_today_immediately(self):
        calls = []

        async def rec():
            calls.append(self.now)
        with mock.patch.dict(os.environ, {"SCHEDULER_MODE": "prod"}), \
                mock.patch.object(scheduler, "_run_day_with_retries", rec):
            for hour, want in ((15, 1), (9, 0)):
                calls.clear()
                self.set_now(datetime(2026, 7, 1, hour, 0))
                task = asyncio.create_task(scheduler.birthday_scheduler())
                await asyncio.sleep(0.05)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                self.assertEqual(len(calls), want, hour)


# =============================================================================
#  Запуск
# =============================================================================


class Startup(unittest.TestCase):
    def run_bot(self, **env):
        full = {k: v for k, v in os.environ.items() if k not in ("BUTTON_SECRET",)}
        full.update({"DB_PATH": os.path.join(fakes.TMP, f"s{_time.time_ns()}.db"),
                     "URL": "127.0.0.1", "MM_PORT": "1", "BUTTON_SECRET": SECRET,
                     "MM_REQUEST_TIMEOUT_SEC": "5", "BUTTON_PORT": "18991"})
        full.update(env)
        return subprocess.run([sys.executable, "bot.py"], cwd=PROJECT, env=full,
                              capture_output=True, text=True, timeout=60)

    def test_unreachable_mattermost_exits_with_code_1(self):
        res = self.run_bot()
        self.assertEqual(res.returncode, 1, res.stderr[-500:])

    def test_short_or_missing_secret_refuses_to_start(self):
        res = self.run_bot(BUTTON_SECRET="abc")
        self.assertEqual(res.returncode, 1)
        self.assertIn("BUTTON_SECRET", res.stderr)

    def test_second_instance_is_refused(self):
        path = os.path.join(fakes.TMP, "lock.db")
        self.assertTrue(common.take_instance_lock(path))
        res = self.run_bot(DB_PATH=path)
        self.assertEqual(res.returncode, 1)
        self.assertIn("другой экземпляр", res.stderr)

    def test_requests_have_a_timeout(self):
        self.assertEqual(common.driver.options["request_timeout"], 30)


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
