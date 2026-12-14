"""Exercise drafts and simulated delivery against an isolated temporary database."""
import hashlib
import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import call, patch

import history
import mailbox163 as mail
import outbound
from credentials import Credentials


class OutboundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        def mock(name, *args, **kwargs):
            guard = patch(name, *args, **kwargs)
            self.addCleanup(guard.stop)
            return guard.start()

        private = self.root / "private"
        private.mkdir()
        mock("history.HISTORY_PATH", private / "history.sqlite3")
        mock("outbound.SETTINGS_PATH", private / "settings.json")
        mock("outbound.CREDENTIAL_PATH", private / "account.bin")
        for name in ("socket.socket", "socket.getaddrinfo", "credentials.load_credentials",
                     "credentials.save_credentials", "mailbox163.smtp_session", "subprocess.run"):
            mock(name, side_effect=AssertionError("No live access in the offline test suite"))
        self.account = Credentials("synthetic@163.com", "FAKEtestOnly", True)
        self.load = mock("outbound.load_credentials", return_value=self.account)
        self.confirm = mock("outbound.confirm_locally", return_value=True)
        self.send = mock("outbound.mail.send_confirmed", return_value={"accepted_by_smtp": True})
        self.session = mock("outbound.mail.imap_session")
        self.client = self.session.return_value.__enter__.return_value
        self.now = 1800000000
        mock("history.time.time", side_effect=lambda: self.now)
        self.sleep = mock("outbound.time.sleep", side_effect=self.advance)
        self.configure()
        self.file = self.root / "示例.pdf"
        self.file.write_bytes(b"fake PDF")

    def configure(self, **settings):
        outbound.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")

    def advance(self, seconds):
        self.now += seconds

    def row(self, name="alice", files=()):
        return outbound.Outgoing(to=f"{name}@example.org", subject=f"{name} 的通知",
                                 body=f"{name} 您好\r\n测试", attachments=[str(p) for p in files])

    def test_default_local_draft_and_user_cancellation(self):
        row = self.row(files=[self.file])
        result = outbound.dispatch(self.account, [row])
        self.assertEqual((result["status"], result["storage"], result["sent_count"]),
                         ("draft", "local", 0))
        self.confirm.assert_not_called()
        draft = result["draft_id"]
        item, = history.load_draft(self.account, draft)
        self.assertEqual(item["body"], "alice 您好\n测试")
        meta, = item["attachments"]
        self.assertEqual(meta["sha256"], hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.assertEqual(meta["filename"], self.file.name)
        self.confirm.return_value = False
        result = outbound.dispatch(self.account, [], draft_id=draft, confirm_send=True)
        self.assertEqual(result["status"], "cancelled")
        self.confirm.assert_called_once_with(self.account, [item], outbound.settings(), "send")
        self.assertEqual(history.get_history(self.account), [])
        self.send.assert_not_called()
        self.session.assert_not_called()

    def test_send_disabled_or_account_changed(self):
        disabled = Credentials(self.account.email, self.account.code, False)
        result = outbound.dispatch(disabled, [self.row()], confirm_send=True)
        self.assertEqual(result["status"], "draft")
        self.assertFalse(result["ok"])
        self.confirm.assert_not_called()
        self.load.return_value = disabled
        result = outbound.dispatch(self.account, [], draft_id=result["draft_id"], confirm_send=True)
        self.assertEqual(result["status"], "stopped")
        self.send.assert_not_called()
        self.assertEqual(history.get_history(self.account), [])

    def test_settings_fail_closed_and_explicit_draft_override(self):
        self.configure(max_batch=999)
        with self.assertRaises(mail.MailError):
            outbound.dispatch(self.account, [self.row()], confirm_send=True)
        self.configure(draft_by_default=False)
        result = outbound.dispatch(self.account, [self.row()], confirm_send=False)
        self.assertEqual(result["status"], "draft")
        self.confirm.assert_not_called()
        self.send.assert_not_called()
        self.confirm.return_value = False
        result = outbound.dispatch(self.account, [self.row()])
        self.assertEqual(result["status"], "cancelled")
        self.send.assert_not_called()

    def test_remote_draft_requires_confirmation_and_only_appends(self):
        self.client.list_folders.return_value = [((), "/", "INBOX"), ((b"\\Drafts",), "/", "待发")]
        self.confirm.return_value = False
        cancelled = outbound.dispatch(self.account, [self.row(files=[self.file])], upload=True)
        self.assertEqual(cancelled["status"], "cancelled")
        self.session.assert_not_called()
        self.confirm.return_value = True
        result = outbound.dispatch(self.account, [], draft_id=cancelled["draft_id"], upload=True)
        self.assertEqual((result["storage"], result["sent_count"]), ("local_and_163", 0))
        self.assertEqual(self.confirm.call_args.args[-1], "upload_draft")
        self.client.append.assert_called_once()
        folder, data = self.client.append.call_args.args
        self.assertEqual(folder, "待发")
        self.assertEqual(self.client.append.call_args.kwargs["flags"], (b"\\Draft",))
        msg = BytesParser(policy=policy.default).parsebytes(data)
        self.assertEqual(msg["To"], self.row().to)
        self.assertEqual(next(msg.iter_attachments()).get_payload(decode=True), self.file.read_bytes())
        self.assertEqual(history.get_history(self.account), [])
        self.send.assert_not_called()

    def test_remote_draft_unknown_result_never_retries(self):
        self.client.list_folders.return_value = [((), "/", "草稿箱")]
        self.client.append.side_effect = OSError("sensitive")
        result = outbound.dispatch(self.account, [self.row()], upload=True)
        self.assertFalse(result["ok"])
        self.assertNotIn("sensitive", str(result))
        self.assertTrue(history.load_draft(self.account, result["draft_id"]))
        self.client.append.assert_called_once()
        self.send.assert_not_called()

    def test_single_delivery_from_draft_with_two_attachments_and_history(self):
        other = self.root / "another.txt"
        other.write_bytes(b"second file")
        row = self.row(files=[self.file, other])
        draft = outbound.dispatch(self.account, [row])["draft_id"]
        with self.assertRaises(mail.MailError):
            outbound.dispatch(self.account, [self.row("other")], draft_id=draft, confirm_send=True)
        result = outbound.dispatch(self.account, [], draft_id=draft, confirm_send=True)
        self.assertEqual((result["status"], result["sent_count"]), ("sent", 1))
        self.send.assert_called_once()
        account, message = self.send.call_args.args
        self.assertEqual(account, self.account)
        self.assertEqual(message["To"], row.to)
        self.assertEqual(message.get_body().get_content().strip(), "alice 您好\n测试")
        self.assertEqual([(part.get_filename(), part.get_payload(decode=True))
                          for part in message.iter_attachments()],
                         [(self.file.name, b"fake PDF"), (other.name, b"second file")])
        entry, = history.get_history(self.account, sent_only=True)
        self.assertEqual(entry["message_id"], str(message["Message-ID"]))
        self.assertEqual(entry["attachments"], [self.file.name, other.name])
        self.assertEqual(entry["draft_id"], draft)
        self.assertNotIn("body", entry)
        self.sleep.assert_not_called()
        self.advance(60)
        repeat = outbound.dispatch(self.account, [], draft_id=draft, confirm_send=True)
        self.assertFalse(repeat["ok"])
        duplicate = outbound.dispatch(self.account, [self.row("new"), row], batch=True, confirm_send=True)
        self.assertFalse(duplicate["ok"])
        self.send.assert_called_once()
        self.assertEqual(history.get_history(self.account), [entry])

    def test_attachment_replaced_after_preview_same_length(self):
        def swap(*args):
            self.file.write_bytes(b"new data")
            return True

        self.confirm.side_effect = swap
        result = outbound.dispatch(self.account, [self.row(files=[self.file])], confirm_send=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["sent_count"], 0)
        self.send.assert_not_called()
        self.assertFalse(history.get_history(self.account, sent_only=True))

    def test_validation_before_preview(self):
        secret = self.root / "example.key"
        secret.write_bytes(b"dummy file")
        for rows in ([self.row(), self.row("ALICE")], [self.row(files=[secret])],
                     [self.row(files=[self.file, self.file])], [self.row(files=["relative.txt"])],
                     [self.row(files=[outbound.SETTINGS_PATH])],
                     [self.row(str(i)) for i in range(6)]):
            with self.assertRaises(mail.MailError):
                outbound.dispatch(self.account, rows, batch=True, confirm_send=True)
        with patch.object(outbound, "MAX_BYTES", 7), self.assertRaises(mail.MailError):
            outbound.dispatch(self.account, [self.row(files=[self.file])], confirm_send=True)
        self.confirm.assert_not_called()
        self.send.assert_not_called()

    def test_batch_individual_recipients_and_intervals(self):
        self.configure(min_interval_seconds=18)
        other = self.root / "other.txt"
        other.write_bytes(b"only for bob")
        rows = [self.row(files=[self.file]), self.row("bob", [other]), self.row("clara")]
        sent_times = []
        self.send.side_effect = lambda *_: sent_times.append(self.now)
        result = outbound.dispatch(self.account, rows, batch=True, confirm_send=True)
        self.assertEqual(result["sent_count"], 3)
        self.confirm.assert_called_once()
        self.assertEqual([it["recipient"] for it in self.confirm.call_args.args[1]], [r.to for r in rows])
        self.assertEqual(sent_times, [1800000000, 1800000018, 1800000036])
        self.assertEqual(self.sleep.call_args_list, [call(18), call(18)])
        messages = [c.args[1] for c in self.send.call_args_list]
        self.assertEqual(len(set(str(m["Message-ID"]) for m in messages)), 3)
        for msg, row in zip(messages, rows, strict=True):
            self.assertEqual(msg.get_all("To"), [row.to])
            self.assertIsNone(msg["Cc"])
            self.assertIsNone(msg["Bcc"])
            self.assertEqual(msg["Subject"], row.subject)
            self.assertEqual([a.get_payload(decode=True) for a in msg.iter_attachments()],
                             [Path(path).read_bytes() for path in row.attachments])
        self.assertEqual(len(history.get_history(self.account, sent_only=True)), 3)
        too_soon = outbound.dispatch(self.account, [self.row("dan")], confirm_send=True)
        self.assertFalse(too_soon["ok"])
        self.assertEqual(self.send.call_count, 3)

    def test_partial_batch_failure_stops_pending_and_blocks_replay(self):
        self.send.side_effect = [None, mail.MailError("模拟拒收")]
        rows = [self.row(name) for name in ("alice", "bob", "clara")]
        result = outbound.dispatch(self.account, rows, batch=True, confirm_send=True)
        self.assertEqual((result["status"], result["sent_count"], result["skipped_count"]),
                         ("stopped", 1, 1))
        self.assertEqual({row["recipient"]: row["status"] for row in history.get_history(self.account)},
                         {rows[0].to: "sent", rows[1].to: "failed", rows[2].to: "cancelled"})
        self.advance(60)
        retry = outbound.dispatch(self.account, [], draft_id=result["draft_id"], batch=True, confirm_send=True)
        self.assertFalse(retry["ok"])
        self.assertEqual(self.send.call_count, 2)

    def test_unknown_delivery_is_recorded_and_never_retried(self):
        self.send.side_effect = mail.DeliveryUnknown("模拟投递后断开")
        result = outbound.dispatch(self.account, [self.row()], confirm_send=True)
        self.assertFalse(result["ok"])
        entry, = history.get_history(self.account)
        self.assertEqual(entry["status"], "unknown")
        self.assertTrue(entry["message_id"])
        self.advance(60)
        retry = outbound.dispatch(self.account, [self.row()], confirm_send=True)
        self.assertFalse(retry["ok"])
        self.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
