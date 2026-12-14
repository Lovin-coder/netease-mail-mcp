"""Offline MCP tests. All state, account and delivery paths are isolated."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from credentials import Credentials


class ToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def mock(name, *args, **kwargs):
            p = patch(name, *args, **kwargs)
            self.addCleanup(p.stop)
            return p.start()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mock("history.HISTORY_PATH", Path(tmp.name) / "test.sqlite3")
        self.account = Credentials("demo@163.com", "example", True)
        self.load = mock("server.load_credentials", return_value=self.account)
        self.recheck = mock("outbound.load_credentials", return_value=self.account)
        self.send = mock("server.mail.send_confirmed", return_value={"accepted_by_smtp": True})
        mock("server.mail.imap_session", side_effect=AssertionError("no network"))
        self.fields = ("demo@example.org", "测试", "仅在本地测试")

    async def test_unconfigured(self):
        self.load.return_value = None
        self.assertFalse((await server.check_connection())["configured"])
        self.assertFalse((await server.send_email(*self.fields))["ok"])
        self.send.assert_not_called()

    async def test_disabled(self):
        self.load.return_value = Credentials("demo@163.com", "example")
        with patch("outbound.confirm_locally") as confirm:
            self.assertFalse((await server.send_email(*self.fields, confirm_send=True))["ok"])
            confirm.assert_not_called()
        self.send.assert_not_called()

    async def test_cancel_and_timeout_and_closed_window(self):
        with patch("outbound.subprocess.run") as process:
            for code, data in [(2, b""), (0, b""), (1, b"APPROVED")]:
                process.return_value = subprocess.CompletedProcess([], code, stdout=data)
                result = await server.send_email(*self.fields, confirm_send=True)
                self.assertEqual(result["status"], "cancelled")
            process.side_effect = subprocess.TimeoutExpired([], 40)
            result = await server.send_email(*self.fields, confirm_send=True)
            self.assertEqual(result["status"], "cancelled")
        self.send.assert_not_called()

    async def test_changed_account_after_confirmation(self):
        self.recheck.return_value = Credentials("demo@163.com", "example")
        with patch("outbound.confirm_locally", return_value=True):
            self.assertFalse((await server.send_email(*self.fields, confirm_send=True))["ok"])
        self.send.assert_not_called()

    async def test_preview_matches_sent_message(self):
        with patch("outbound.subprocess.run") as process:
            process.return_value = subprocess.CompletedProcess([], 0, stdout=b"APPROVED")
            self.assertTrue((await server.send_email(*self.fields, confirm_send=True))["ok"])
        self.send.assert_called_once()
        msg = self.send.call_args.args[1]
        preview = json.loads(process.call_args.kwargs["input"])
        self.assertEqual(preview["sender"], msg["From"])
        self.assertEqual(preview["items"], [{"recipient": msg["To"], "subject": msg["Subject"],
                                             "body": msg.get_content().rstrip("\n"), "attachments": []}])
        self.assertNotIn(self.fields[0], process.call_args.args[0])

    async def test_mcp_draft_roundtrip(self):
        tools = {t.name for t in await server.mcp.list_tools()}
        self.assertEqual(tools, {"check_connection", "create_draft", "send_email", "batch_send",
                                 "read_email", "search_emails", "check_replies", "get_send_history"})
        with patch("outbound.confirm_locally") as confirm:
            request = {"messages": [{"to": f"demo{i}@example.org", "subject": "测试",
                                     "body": "测试正文"} for i in range(2)]}
            draft = json.loads((await server.mcp.call_tool("batch_send", request))[0].text)
            self.assertEqual(draft["status"], "draft")
            saved = json.loads((await server.mcp.call_tool("get_send_history", {"draft_id": draft["draft_id"]}))[0].text)
            self.assertEqual(len(saved["messages"]), 2)
            self.assertEqual((await server.create_draft(*self.fields))["status"], "draft")
            self.assertEqual((await server.send_email(*self.fields))["status"], "draft")
            self.assertEqual(len((await server.get_send_history(include_drafts=True))["recent_drafts"]), 3)
            self.assertEqual((await server.check_replies())["sent_count"], 0)
            confirm.assert_not_called()
            self.send.assert_not_called()

    async def test_temporary_limits_can_only_tighten(self):
        rows = [server.Outgoing(to=self.fields[0], subject="测试", body="正文")]
        with patch("outbound.confirm_locally", return_value=True) as confirm:
            for changes in ({"interval_seconds": 10}, {"max_batch": 6}):
                result = await server.batch_send(rows, confirm_send=True, **changes)
                self.assertFalse(result["ok"])
            confirm.assert_not_called()
            result = await server.batch_send(rows, confirm_send=True, interval_seconds=30, max_batch=2)
            self.assertEqual(result["status"], "sent")
            self.assertEqual(confirm.call_args.args[2].min_interval_seconds, 30)
            self.assertEqual(confirm.call_args.args[2].max_batch, 2)
        self.assertEqual(server.outbound.settings().min_interval_seconds, 15)

    async def test_unexpected_error_is_redacted(self):
        self.load.side_effect = ValueError("sensitive details")
        result = await server.check_connection()
        self.assertFalse(result["ok"])
        self.assertNotIn("sensitive", str(result))


if __name__ == "__main__":
    unittest.main()
