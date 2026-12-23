"""The app's native screens: numbers must match what the bot itself stores."""

import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import herald
import test_herald_app
from test_herald_app import DRAFT, GROUP


class BoardTests(test_herald_app.AppTests):
    async def board(self, view, days=7):
        reply = await self.door.handle({"op": "board", "view": view, "days": days})
        json.dumps(reply)  # must travel as JSON
        return reply["board"]

    def day(self, ago=0):
        return (self.control.cfg.local_now() - timedelta(days=ago)).strftime("%Y-%m-%d")

    async def stat(self, ago, key, value):
        await self.store.ex("INSERT INTO daily_stats(day,key,value) VALUES(?,?,?)", (self.day(ago), key, value))

    async def test_every_view_works_on_an_empty_database(self):
        for view in ("overview", "leads", "ads", "team", "settings"):
            for days in (7, 30, 90, 12345):
                with self.subTest(view=view, days=days):
                    self.assertTrue(await self.board(view, days))

    async def test_unknown_view_is_refused(self):
        for view in ("nope", "view", "__init__", None, ["leads"]):
            with self.subTest(view=view), self.assertRaises(Exception):
                await self.door.handle({"op": "board", "view": view})

    async def test_series_totals_and_comparison(self):
        for ago, key, value in ((0, "posts", 3), (6, "posts", 4), (7, "posts", 9), (0, "lead_irrelevant", 5),
                                (0, "lead_seller", 2), (1, "dm_out", 1), (1, "lead_replies", 2)):
            await self.stat(ago, key, value)
        o = await self.board("overview")
        self.assertEqual([d["day"] for d in o["series"]], [self.day(n) for n in range(6, -1, -1)])
        self.assertEqual((o["totals"]["posts"], o["totals"]["filtered"], o["totals"]["replies"]), (7, 7, 3))
        self.assertIsNone(o["before"], "the week before was not recorded in full")
        await self.stat(13, "joins", 1)
        o = await self.board("overview")
        self.assertEqual((o["before"]["posts"], o["before"]["joins"]), (9, 1))
        self.assertEqual(len(o["hours"]), 24)

    async def test_waiting_lead_and_its_answer(self):
        rid = await self.lead()
        leads = await self.board("leads")
        item, = leads["waiting"]
        self.assertEqual((item["id"], item["draft"], item["can_send"], item["name"]), (rid, DRAFT, True, "مشتری"))
        self.assertEqual((leads["total"], sum(d["n"] for d in leads["by_day"])), (1, 1))
        self.assertEqual((await self.board("overview"))["waiting"], 1)
        await self.press(f"h:revdo:reject:{rid}:0")
        self.assertEqual((await self.board("leads"))["waiting"], [])

    async def test_own_answer_in_one_go(self):
        rid = await self.lead()
        await self.press(f"h:in:revans:{rid}")
        await self.type("جواب خودم")
        item, = (await self.board("leads"))["waiting"]
        self.assertEqual((item["own"], item["can_send"]), ("جواب خودم", False))

    async def test_texts_and_groups(self):
        tid = await self.store.add_text("متن @kanal")
        await self.store.ex("INSERT INTO groups(chat_id,title,members,enabled,account_id,muted_until) VALUES(?,?,?,1,1,?)",
                            (GROUP, "گروه", 50, herald.PERMANENT_MUTE.isoformat(timespec="seconds")))
        for ok, deleted in ((1, 1), (1, 0), (0, 0)):
            await self.store.ex("INSERT INTO post_log(group_id,text_id,sent_at,ok,deleted,account_id) VALUES(?,?,?,?,?,1)",
                                (GROUP, tid, herald.utcnow(), ok, deleted))
        ads = await self.board("ads", 90)
        text, = ads["texts"]
        self.assertEqual((text["number"], text["sent"], text["deleted"]), (1, 2, 1))
        self.assertEqual(ads["span"], 30)
        self.assertEqual(ads["delivery"][-1], {"day": self.day(), "ok": 2, "failed": 1, "deleted": 1})
        group, = ads["groups"]
        self.assertEqual((group["muted"], group["muted_until"], group["today"]), (True, None, 2))
        self.assertEqual(group["limit"], 1)  # no daily cap drawn yet
        await self.store.ex("UPDATE groups SET daily_limit=4")
        self.assertEqual((await self.board("ads"))["groups"][0]["limit"], 4)

    async def test_team_shows_accounts_and_admins(self):
        await self.store.add_account("a")
        await self.store.ex("INSERT INTO panel_admins VALUES(20,'سارا',NULL,'leads',?)", (herald.utcnow(),))
        self.store.panel_admins[20] = frozenset({"leads"})
        team = await self.board("team", 30)
        self.assertEqual([a["label"] for a in team["accounts"]], ["اکانت ۱"])
        self.assertEqual(len(team["accounts"][0]["days"]), 14)
        self.assertEqual((team["admins"][0]["name"], team["admins"][0]["perms"]), ("سارا", ["leads"]))
        self.assertNotIn("session", json.dumps(team))

    async def test_learning_choice_works_from_the_app(self):
        cur = await self.store.ex(
            "INSERT INTO admin_answers(admin_id,admin_name,account_id,kind,sender_id,topic,incoming,draft,body,own,mode,ok,learning,"
            "created_at) VALUES(20,'سارا',1,'lead',200,'','سلام','','جواب سارا',1,'g',1,'pending',?)", (herald.utcnow(),))
        self.assertEqual((await self.board("team"))["answers"][0]["learning"], "pending")
        await self.press(f"aa:no:{cur.lastrowid}")
        self.assertEqual((await self.board("team"))["answers"][0]["learning"], "no")

    async def test_answers_topic_is_made_before_the_first_answer(self):
        self.control.cfg.lead_chat_id = GROUP
        self.bot.create_forum_topic = AsyncMock(side_effect=[ValueError("CHANNEL_FORUM_MISSING"), ValueError("CHAT_ADMIN_REQUIRED"), 77])
        self.bot.send_message = AsyncMock()
        problems = []

        async def pause(_):
            problems.append((await self.board("team"))["topic_problem"])
            if len(problems) == 4:
                raise asyncio.CancelledError
        with patch.object(herald.asyncio, "sleep", pause), self.assertRaises(asyncio.CancelledError):
            await self.control.answers_topic_loop()
        self.assertEqual(problems, ["topics_off", "no_right", "", ""])
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_to"], 77)

    async def test_exact_setting_keeps_every_rule(self):
        async def value(key):
            return next(f["value"] for s in (await self.board("settings"))["sections"] for f in s["fields"] if f["key"] == key)

        self.assertFalse((await self.press("h:setv:gap_max:90"))["alert"])
        self.assertEqual(await value("gap_max"), 90)
        self.assertTrue((await self.press("h:setv:gap_min:200"))["alert"], "min above max")
        self.assertTrue((await self.press("h:setv:free_reply:1"))["alert"], "no text yet")
        for bad in ("h:setv:gap_max", "h:setv:gap_max:x", "h:setv:gap_max:-5", "h:setv:nope:1", "h:setv:gap_max:۹"):
            self.assertTrue((await self.press(bad))["alert"], bad)
        await self.press("h:setv:gap_max:99999")
        self.assertEqual(await value("gap_max"), 480)


# Only the fixture of AppTests is wanted here, not its tests again.
for _name in [n for n in dir(test_herald_app.AppTests) if n.startswith("test_") and n not in BoardTests.__dict__]:
    setattr(BoardTests, _name, None)
del test_herald_app

if __name__ == "__main__":
    unittest.main()
