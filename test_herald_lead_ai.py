import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import herald


class ModelEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, **headers):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode("utf-8"))

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get("Authorization"), None))
        if self.path == "/v1/models":
            self.respond(200, {"data": [{"id": "nomic-embed-text:latest"}, {"id": "local-qwen"}]})
        elif self.path == "/redirect/models":
            self.respond(302, {}, Location="/v1/models")
        else:
            self.respond(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers.get("Authorization"), body))
        if self.path != "/v1/chat/completions":
            self.respond(404, {})
            return
        status, text = self.server.completion
        self.respond(status, {"choices": [{"message": {"content": text}}]})


class LeadAITests(unittest.IsolatedAsyncioTestCase):
    chat_id = -1000000001234
    group_id = -1000000005234
    lead_msg_id = 23
    report_id = 90
    preview_id = 91
    reply = "سلام، سرویس را برای چه دستگاهی می‌خواهید؟"

    async def asyncSetUp(self):
        env = patch.dict("os.environ", {
            "LEAD_AI_BASE_URL": "", "LEAD_AI_MODEL": "", "LEAD_AI_API_KEY": "", "LEAD_AI_CONTEXT": "",
        })
        self.addCleanup(env.stop)
        env.start()
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.cfg.lead_chat_id = self.chat_id
        self.cfg.admin_ids = [1]
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.mgr = herald.Accounts(self.store, self.cfg, self.settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.bot = AsyncMock()
        self.control = herald.Control(self.bot, self.store, self.cfg, self.mgr)
        await self.store.queue_lead_v2(
            group_id=self.group_id, msg_id=self.lead_msg_id, account_id=1, sender_id=123,
            sender_name="مشتری", sender_username="private_handle", group_title="گروه واقعی",
            msg_link="https://t.me/example/23", body="سرویس رایگان دارید؟", category="free", score=9,
        )

    def model_url(self):
        model = ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint)
        model.calls = []
        model.completion = (200, f"<think>hidden</think>{self.reply}")
        thread = threading.Thread(target=model.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(model.server_close)
        self.addCleanup(thread.join, 1)
        self.addCleanup(model.shutdown)
        self.endpoint = model
        return f"http://127.0.0.1:{model.server_port}"

    def callback(self, action, message_id=None, user_id=1):
        chat = SimpleNamespace(id=self.chat_id, type="supergroup")
        msg = SimpleNamespace(
            chat=chat, message_id=self.report_id if message_id is None else message_id,
            reply=AsyncMock(return_value=SimpleNamespace(message_id=self.preview_id)),
        )
        sender = SimpleNamespace(id=user_id, first_name="Admin", last_name="")
        return SimpleNamespace(
            data=f"ld:{action}:{self.group_id}:{self.lead_msg_id}",
            from_user=sender, message=msg, answer=AsyncMock(),
        )

    async def test_local_endpoint_discovers_model_and_only_sends_lead_text(self):
        url = self.model_url()
        await self.store.set("lead_ai_url", f"{url}/v1/chat/completions")
        with patch.dict("os.environ", {"LEAD_AI_API_KEY": "test-key"}):
            model, reply = await self.control.lead_ai.suggest("سرویس رایگان دارید؟")
        self.assertEqual(model, "local-qwen")
        self.assertEqual(reply, self.reply)
        self.assertEqual(self.endpoint.calls[0], ("/v1/models", "Bearer test-key", None))
        path, auth, payload = self.endpoint.calls[1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(auth, "Bearer test-key")
        self.assertEqual(payload["model"], "local-qwen")
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "سرویس رایگان دارید؟"})
        self.assertFalse(payload["stream"])

    async def test_panel_requires_endpoint_and_off_prevents_model_calls(self):
        panel = self.control.panel
        self.assertTrue((await panel.r_setn(None, ["lead_ai", "1"])).alert)
        url = self.model_url()
        _, done = await panel._take_lead_ai_url(SimpleNamespace(text=url), "")
        self.assertTrue(done)
        self.assertFalse((await panel.r_setn(None, ["lead_ai", "1"])).alert)
        panel_view = await panel.v_setcat("ai")
        self.assertIn(f"{url}/v1", panel_view.text)
        await panel.r_setn(None, ["lead_ai", "-1"])
        await self.control.feed_callback(self.callback("ai"))
        self.assertEqual(self.endpoint.calls, [])
        self.mgr.send_reply.assert_not_called()
        restored = herald.Settings(self.store, self.cfg)
        await restored.load()
        self.assertEqual(restored.get("lead_ai"), 0)

    async def test_draft_requires_same_operator_and_sends_once(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        generate = self.callback("ai")
        await self.control.feed_callback(generate)
        self.mgr.send_reply.assert_not_called()
        self.assertIn(self.reply, generate.message.reply.await_args.args[0])
        wrong_operator = self.callback("ais", self.preview_id, user_id=2)
        await self.control.feed_callback(wrong_operator)
        self.mgr.send_reply.assert_not_called()
        confirm = self.callback("ais", self.preview_id)
        await self.control.feed_callback(confirm)
        await self.control.feed_callback(confirm)
        self.assertEqual(self.mgr.send_reply.await_count, 1)
        args, kwargs = self.mgr.send_reply.await_args
        self.assertEqual((args[0]["group_id"], args[0]["msg_id"]), (self.group_id, self.lead_msg_id))
        self.assertEqual(args[1:], (self.reply, "g"))
        self.assertEqual(kwargs, {"plain": True})
        self.assertEqual(len(await self.store.lead_replies(self.group_id, self.lead_msg_id)), 1)

    async def test_model_errors_and_redirects_never_send_a_lead_reply(self):
        url = self.model_url()
        await self.settings.set("lead_ai", 1)
        await self.store.set("lead_ai_url", f"{url}/redirect")
        failed = self.callback("ai")
        await self.control.feed_callback(failed)
        self.assertEqual([entry[0] for entry in self.endpoint.calls], ["/redirect/models"])
        self.assertIn("302", failed.message.reply.await_args.args[0])

        await self.store.set("lead_ai_url", url)
        self.endpoint.completion = (200, "برای اطلاعات بیشتر به https://example.de بروید.")
        await self.control.feed_callback(failed)
        self.assertIn("لینک دارد", failed.message.reply.await_args.args[0])
        self.assertEqual(self.control._ai_drafts, {})
        self.mgr.send_reply.assert_not_called()

    async def test_switch_off_after_draft_prevents_confirmation(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.control.feed_callback(self.callback("ai"))
        await self.control.panel.r_setn(None, ["lead_ai", "-1"])
        await self.control.feed_callback(self.callback("ais", self.preview_id))
        self.assertEqual(self.control._ai_drafts, {})
        self.mgr.send_reply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
