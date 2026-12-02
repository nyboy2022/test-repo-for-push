"""Backfill from the admin console: planning, de-duplication, sending, and the HTTP endpoints. No network."""
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import backfill_recent as backfill
import config_web as web
import delivery_record as record
import discord_forwarder as core

SECRET = "SuperSecretWebhookValue-123"
URL = f"https://discord.com/api/webhooks/555/{SECRET}"
LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
NOW = datetime.now(timezone.utc)


def snowflake(minutes_ago: float, extra: int = 0) -> str:
    return str(record.snowflake_at(NOW - timedelta(minutes=minutes_ago)) + extra)


def message(message_id: str, author: str = "7", **changes):
    item = {"id": message_id, "timestamp": record.snowflake_time(message_id).isoformat(), "author": {"id": author, "username": "user"}, "content": "hello"}
    item.update(changes); return item


def reply(status, body=None):
    item = MagicMock(status_code=status); item.json.return_value = body if body is not None else {}; return item


class FakeDiscord:
    """Answers the few read-only Discord API calls a backfill makes."""

    def __init__(self, channels: dict, info: dict | None = None, guild_channels: list | None = None, me: str = "99"):
        self.channels = channels; self.info = info or {}; self.guild_channels = guild_channels or []; self.me = me; self.calls = []

    def get(self, url, params=None, **_):
        self.calls.append((url, dict(params or {})))
        path = url.split("/api/v9", 1)[1]
        if path == "/users/@me": return reply(200, {"id": self.me})
        if path.startswith("/guilds/"): return reply(200, self.guild_channels)
        parts = path.strip("/").split("/")
        if len(parts) == 2: return reply(200, self.info.get(parts[1], {"id": parts[1], "type": 0, "name": "general"}))
        channel = parts[1]; content = self.channels.get(channel)
        if isinstance(content, int): return reply(content)
        after = int(params["after"]); newer = sorted((item for item in content or [] if int(item["id"]) > after), key=lambda item: int(item["id"]))[:int(params["limit"])]
        return reply(200, list(reversed(newer)))


def config(channel_id="123"):
    return {"accounts": [{"id": "one", "name": "一号", "user_token": "a" * 40}], "forward_rules": [{"account_id": "one", "channel_id": channel_id, "webhook_url": URL, "allow_automated": False}], "options": {}}


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup); self.root = Path(self.folder.name)
        self.sent = backfill.SentLog(self.root / "sent.json")
        sleeper = patch.object(backfill.time, "sleep"); sleeper.start(); self.addCleanup(sleeper.stop)
        delivered = patch.object(record, "DELIVERED_PATH", self.root / "delivered.log"); delivered.start(); self.addCleanup(delivered.stop)
        targets = patch.dict(record._targets, clear=True); targets.start(); self.addCleanup(targets.stop)


class SnowflakeTests(unittest.TestCase):
    def test_round_trip(self):
        moment = datetime(2026, 11, 12, 16, 13, 5, tzinfo=timezone.utc)
        self.assertEqual(record.snowflake_time(record.snowflake_at(moment)), moment)

    def test_known_message_id(self):
        # An ID Discord would give a message sent at 2026-11-12 16:13:05 UTC.
        self.assertEqual(record.snowflake_time("1570471506083840123").strftime("%Y-%m-%d %H:%M"), "2026-11-12 16:13")


class DeliveryRecordTests(Base):
    def test_record_and_index(self):
        path = self.root / "delivered.log"; record.record("555", "123", "42", path)
        index = record.DeliveredIndex.load(path, [])
        self.assertTrue(index.delivered("555", "999", "42")); self.assertTrue(index.delivered("777", "123", "42")); self.assertFalse(index.delivered("777", "999", "42"))

    def test_old_forwarder_log_lines_count(self):
        log = self.root / "forwarder.log"
        log.write_text("2026-11-12 16:13:05,263 INFO [一号] 转发成功 channel=123 message=1570471506083840123 parts=1\nnoise\n", encoding="utf-8")
        index = record.DeliveredIndex.load(self.root / "missing.log", [log])
        self.assertTrue(index.delivered("555", "123", "1570471506083840123"))
        self.assertEqual(index.last_delivered(["123"]).strftime("%Y-%m-%d %H:%M"), "2026-11-12 16:13")
        self.assertIsNone(index.last_delivered(["456"]))

    def test_trim_keeps_recent_lines(self):
        path = self.root / "delivered.log"
        path.write_text(f"555 1 {snowflake(90 * 1440)}\n555 1 {snowflake(10)}\ngarbage\n", encoding="utf-8")
        self.assertEqual(record.trim(path), 1)
        self.assertEqual(path.read_text(encoding="utf-8"), f"555 1 {snowflake(10)}\n")

    def test_record_never_contains_secret(self):
        path = self.root / "delivered.log"; record.record(backfill.webhook_id(URL), "1", "2", path)
        self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))


class PlanTests(Base):
    def plan(self, fake, cfg=None, since_minutes=600, delivered=None, **kwargs):
        return backfill.plan_backfill(cfg or config(), "one", kwargs.pop("source", "123"), NOW - timedelta(minutes=since_minutes), session=fake, sent=self.sent, delivered=delivered or record.DeliveredIndex(), **kwargs)

    def test_pages_through_with_after(self):
        items = [message(snowflake(500, n)) for n in range(150)]
        fake = FakeDiscord({"123": items}); plan = self.plan(fake)
        self.assertEqual(len(plan.messages), 150)
        pages = [params for url, params in fake.calls if url.endswith("/messages")]
        self.assertEqual(len(pages), 2); self.assertEqual(int(pages[1]["after"]), max(int(item["id"]) for item in items[:100]))
        self.assertEqual([m["id"] for _, m in plan.messages], sorted((item["id"] for item in items), key=int))

    def test_messages_before_since_are_ignored(self):
        fake = FakeDiscord({"123": [message(snowflake(700)), message(snowflake(100))]})
        self.assertEqual([m["id"] for _, m in self.plan(fake).messages], [snowflake(100)])

    def test_already_delivered_and_backfilled_are_skipped(self):
        live, done, new = snowflake(300), snowflake(200), snowflake(100)
        fake = FakeDiscord({"123": [message(live), message(done), message(new)]})
        self.sent.add("555", done)
        plan = self.plan(fake, delivered=record.DeliveredIndex(by_channel={"123": {live}}))
        self.assertEqual([m["id"] for _, m in plan.messages], [new]); self.assertEqual(plan.skipped, 2)
        self.assertEqual(len(self.plan(fake, delivered=record.DeliveredIndex(by_channel={"123": {live}}), force=True).messages), 3)

    def test_filters_apply(self):
        fake = FakeDiscord({"123": [message(snowflake(100), author="99"), message(snowflake(90), webhook_id="555"), message(snowflake(80))]})
        self.assertEqual(len(self.plan(fake).messages), 1)

    def test_category_expands_to_text_channels(self):
        fake = FakeDiscord({"1": [message(snowflake(100))], "2": [message(snowflake(90))], "3": 403},
                           info={"900": {"id": "900", "type": 4, "guild_id": "50"}},
                           guild_channels=[{"id": "1", "parent_id": "900", "type": 0, "name": "a", "position": 1}, {"id": "2", "parent_id": "900", "type": 5, "name": "b", "position": 2},
                                           {"id": "3", "parent_id": "900", "type": 0, "name": "c", "position": 3}, {"id": "4", "parent_id": "900", "type": 2, "name": "voice"}, {"id": "5", "parent_id": "777", "type": 0}])
        plan = self.plan(fake, cfg=config("900"), source="900")
        self.assertTrue(plan.is_category); self.assertEqual([c["id"] for c in plan.channels], ["1", "2", "3"])
        self.assertEqual(len(plan.messages), 2); self.assertIn("HTTP 403", plan.channels[2]["error"])

    def test_unreadable_source_raises(self):
        fake = FakeDiscord({}); fake.get = MagicMock(return_value=reply(403))
        with self.assertRaises(backfill.ChannelUnavailable): self.plan(fake)

    def test_limit_keeps_earliest_and_flags(self):
        items = [message(snowflake(500 - n)) for n in range(5)]
        plan = self.plan(FakeDiscord({"123": items}), max_messages=3)
        self.assertTrue(plan.truncated); self.assertEqual([m["id"] for _, m in plan.messages], [item["id"] for item in items[:3]])

    def test_summary_has_no_secret(self):
        summary = self.plan(FakeDiscord({"123": [message(snowflake(100))]})).summary()
        self.assertNotIn(SECRET, json.dumps(summary)); self.assertEqual(summary["pending"], 1); self.assertEqual(summary["webhook_id"], "555")


class SendTests(Base):
    def make_plan(self, count, category=False):
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=category, since=NOW)
        plan.messages = [({"id": "1", "name": "general"}, message(snowflake(100 - n))) for n in range(count)]; return plan

    def test_sends_records_and_reports_progress(self):
        session = MagicMock(); session.post.return_value = reply(200); seen = []
        done = backfill.send_backfill(self.make_plan(3, category=True), progress=lambda i, total, _: seen.append((i, total)), session=session, sent=self.sent)
        self.assertEqual(done, 3); self.assertEqual(seen, [(1, 3), (2, 3), (3, 3)])
        self.assertTrue(self.sent.has("555", snowflake(100)))
        self.assertTrue(session.post.call_args.kwargs["json"]["username"].startswith("[#general]"))

    def test_cancel_stops_between_messages(self):
        session = MagicMock(); session.post.return_value = reply(200); stop = threading.Event()
        done = backfill.send_backfill(self.make_plan(5), progress=lambda i, *_: stop.set() if i == 2 else None, cancelled=stop.is_set, session=session, sent=self.sent)
        self.assertEqual(done, 2); self.assertEqual(session.post.call_count, 2)

    def test_webhook_failure_raises(self):
        session = MagicMock(); session.post.return_value = reply(404)
        with self.assertRaises(RuntimeError): backfill.send_backfill(self.make_plan(2), session=session, sent=self.sent)
        self.assertFalse(self.sent.has("555", snowflake(100)))


class ReplyTests(Base):
    def reply_message(self, parent, **changes):
        item = message(snowflake(50), type=19, message_reference={"message_id": parent["id"] if parent else snowflake(60)}, referenced_message=parent)
        item.update(changes); return item

    def test_reply_info_from_rest_message(self):
        parent = message(snowflake(60), content="Spy 739c .90 <@&1372> <@&9475>")
        info = core.reply_info(self.reply_message(parent))
        self.assertEqual((info.source_id, info.author, info.text), (parent["id"], "user", "Spy 739c .90"))
        self.assertTrue(core.reply_info(self.reply_message(None)).deleted)
        self.assertIsNone(core.reply_info(message(snowflake(50))))
        self.assertIsNone(core.reply_info(self.reply_message(parent, message_snapshots=[{"message": {"content": "x"}}])))

    def test_quote_is_one_short_line(self):
        parent = message(snowflake(60), content="a\n" + "b" * 300)
        text = core.quote_text(parent)
        self.assertNotIn("\n", text); self.assertEqual(len(text), core.REPLY_QUOTE_LIMIT); self.assertTrue(text.endswith("…"))
        self.assertEqual(core.quote_text(message(snowflake(60), content="", attachments=[{"url": "https://cdn.discordapp.com/a.png"}])), "[附件]")
        self.assertEqual(core.reply_quote(core.ReplyInfo("1", "_forbe", "Spy 739c .90"), "https://discord.com/channels/1/2/3"), "> ↪ **\\_forbe**：Spy 739c .90 [↗ 原消息](<https://discord.com/channels/1/2/3>)")

    def test_backfill_reply_quotes_and_links_earlier_copy(self):
        parent = message(snowflake(60), content="Spy 739c .90 <@&1372>")
        child = self.reply_message(parent, content="Trimmed at 1.00 <@&1372>")
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        plan.messages = [({"id": "123"}, parent), ({"id": "123"}, child)]
        session = MagicMock(); session.post.side_effect = [reply(200, {"id": "9001"}), reply(200, {"id": "9002"})]
        session.get.return_value = reply(200, {"guild_id": "77", "channel_id": "88"})
        backfill.send_backfill(plan, session=session, sent=self.sent)
        first, second = (call.kwargs["json"]["content"] for call in session.post.call_args_list)
        self.assertFalse(first.startswith(">"))
        self.assertTrue(second.startswith("> ↪ **user**：Spy 739c .90 [↗ 原消息](<https://discord.com/channels/77/88/9001>)\nTrimmed at 1.00"))
        self.assertIn("wait=true", session.post.call_args.args[0])
        self.assertIn(f"555 123 {child['id']} 9002", (self.root / "delivered.log").read_text(encoding="utf-8"))
        session.get.assert_called_once()

    def test_marked_rule_tags_backfilled_messages(self):
        parent = message(snowflake(60), content="Spy 739c .90")
        plan = backfill.BackfillPlan(rule={"mark_reply": True}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        plan.messages = [({"id": "123"}, parent), ({"id": "123"}, self.reply_message(parent, content="Trimmed"))]
        session = MagicMock(); session.post.side_effect = [reply(200, {"id": "9001"}), reply(200, {"id": "9002"})]
        session.get.return_value = reply(200, {"guild_id": "77", "channel_id": "88"})
        backfill.send_backfill(plan, session=session, sent=self.sent)
        first, second = (call.kwargs["json"]["content"] for call in session.post.call_args_list)
        self.assertEqual(first, "🟢 **新消息**\nSpy 739c .90")
        self.assertTrue(second.startswith("> 🔵 **回复** **user**：Spy 739c .90 [↗ 原消息]"))

    def test_reply_to_unknown_copy_still_quotes(self):
        parent = message(snowflake(60), content="Spy 739c .90")
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        plan.messages = [({"id": "123"}, self.reply_message(parent))]
        session = MagicMock(); session.post.return_value = reply(200, {"id": "1"})
        backfill.send_backfill(plan, session=session, sent=self.sent)
        content = session.post.call_args.kwargs["json"]["content"]
        self.assertTrue(content.startswith("> ↪ **user**：Spy 739c .90\n")); session.get.assert_not_called()


class EndpointTests(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True; self.client = web.app.test_client()
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup); root = Path(self.folder.name)
        for name, path in {"CONFIG_PATH": root / "config.json", "STATUS_PATH": root / "status.json", "AUDIT_PATH": root / "audit.log", "ADMIN_STATE_PATH": root / "state.json", "BASE_DIR": root}.items():
            patcher = patch.object(web, name, path); patcher.start(); self.addCleanup(patcher.stop)
        delivered = patch.object(record, "DELIVERED_PATH", root / "delivered.log"); delivered.start(); self.addCleanup(delivered.stop)
        web._delivered_cache.clear(); web._backfill.clear(); web._backfill.update(state="idle"); web._backfill_cancel.clear()
        web.CONFIG_PATH.write_text(json.dumps(config()), encoding="utf-8")
        self.probe = patch.object(web, "probe_webhook", return_value={"ok": True, "status": 200}); self.probe.start(); self.addCleanup(self.probe.stop)

    def post(self, path, body=None, token=True):
        return self.client.post(path, json=body or {}, environ_base=LOCAL, headers={"X-Admin-Token": web.ADMIN_TOKEN} if token else {})

    def body(self, minutes=60, channel="123", account="one"):
        return {"account_id": account, "channel_id": channel, "since": (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()}

    def test_token_required(self):
        for path in ("/api/backfill/preview", "/api/backfill/start", "/api/backfill/cancel"):
            self.assertEqual(self.post(path, self.body(), token=False).status_code, 403, path)

    def test_bad_requests_are_explained(self):
        cases = [({**self.body(), "channel_id": "abc"}, "来源 ID"), (self.body(minutes=-10), "早于现在"), (self.body(minutes=31 * 1440), "30 天"),
                 ({**self.body(), "since": "yesterday"}, "起始时间"), ({**self.body(), "since": "2026-11-12T10:00"}, "时区"), (self.body(channel="456"), "先保存"), (self.body(account="two"), "先保存")]
        for payload, expected in cases:
            response = self.post("/api/backfill/preview", payload)
            self.assertEqual(response.status_code, 400, payload); self.assertIn(expected, response.get_json()["error"], payload)

    def test_dead_webhook_is_refused(self):
        self.probe.stop(); probe = patch.object(web, "probe_webhook", return_value={"ok": False, "status": 404}); probe.start(); self.addCleanup(probe.stop)
        response = self.post("/api/backfill/preview", self.body())
        self.assertEqual(response.status_code, 400); self.assertIn("已失效", response.get_json()["error"])

    def test_preview_returns_summary_without_secret(self):
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        with patch.object(backfill, "plan_backfill", return_value=plan) as planner:
            response = self.post("/api/backfill/preview", self.body())
        self.assertEqual(response.status_code, 200); self.assertNotIn(SECRET, response.get_data(as_text=True))
        self.assertEqual(planner.call_args.kwargs["max_messages"], web.BACKFILL_MAX_MESSAGES)

    def test_unreadable_channel_message(self):
        with patch.object(backfill, "plan_backfill", side_effect=backfill.ChannelUnavailable("HTTP 403")):
            response = self.post("/api/backfill/preview", self.body())
        self.assertIn("无法读取", response.get_json()["error"])

    def test_script_errors_are_redacted(self):
        with patch.object(backfill, "plan_backfill", side_effect=RuntimeError(f"boom {URL}")):
            response = self.post("/api/backfill/preview", self.body())
        self.assertNotIn(SECRET, response.get_data(as_text=True))

    def wait_for(self, states):
        for _ in range(200):
            status = self.client.get("/api/backfill/status", environ_base=LOCAL).get_json()["backfill"]
            if status["state"] in states: return status
            time.sleep(.01)
        self.fail(f"backfill stayed {status['state']}")

    def test_job_runs_once_at_a_time_and_finishes(self):
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        plan.messages = [({"id": "123"}, message(snowflake(10)))] * 2
        gate = threading.Event()
        def fake_send(plan, progress, cancelled):
            gate.wait(2); progress(1, 2, "x"); progress(2, 2, "y"); return 2
        with patch.object(backfill, "plan_backfill", return_value=plan), patch.object(backfill, "send_backfill", side_effect=fake_send):
            self.assertEqual(self.post("/api/backfill/start", self.body()).status_code, 200)
            self.assertEqual(self.post("/api/backfill/start", self.body()).status_code, 409)
            gate.set(); status = self.wait_for({"done"})
        self.assertEqual((status["done"], status["total"]), (2, 2))
        self.assertIn("backfill_done", web.AUDIT_PATH.read_text(encoding="utf-8"))

    def test_cancel(self):
        plan = backfill.BackfillPlan(rule={}, webhook_url=URL, hook_id="555", source_id="123", is_category=False, since=NOW)
        plan.messages = [({"id": "123"}, message(snowflake(10)))] * 3
        def fake_send(plan, progress, cancelled):
            progress(1, 3, "x")
            for _ in range(200):
                if cancelled(): return 1
                time.sleep(.01)
            return 3
        with patch.object(backfill, "plan_backfill", return_value=plan), patch.object(backfill, "send_backfill", side_effect=fake_send):
            self.post("/api/backfill/start", self.body()); self.wait_for({"sending"})
            self.assertEqual(self.post("/api/backfill/cancel").status_code, 200)
            status = self.wait_for({"cancelled"})
        self.assertEqual(status["done"], 1)
        self.assertEqual(self.post("/api/backfill/cancel").status_code, 409)

    def test_failure_is_reported_without_secret(self):
        with patch.object(backfill, "plan_backfill", side_effect=RuntimeError(f"Webhook returned HTTP 404 {URL}")):
            self.post("/api/backfill/start", self.body()); status = self.wait_for({"failed"})
        self.assertNotIn(SECRET, json.dumps(status))

    def test_last_sent(self):
        (web.BASE_DIR / "forwarder.log").write_text("x INFO [a] 转发成功 channel=123 message=1570471506083840123 parts=1\n", encoding="utf-8")
        data = self.client.get("/api/backfill/last-sent?channel_id=123", environ_base=LOCAL).get_json()
        self.assertTrue(data["last_sent"].startswith("2026-11-12T16:13"))
        self.assertIsNone(self.client.get("/api/backfill/last-sent?channel_id=456", environ_base=LOCAL).get_json()["last_sent"])


if __name__ == "__main__":
    unittest.main()
