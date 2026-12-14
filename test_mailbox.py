"""Offline IMAP/SMTP contract tests. Use synthetic accounts and MIME only."""

import datetime as dt
import smtplib
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, call, patch

import mailbox163 as mail


class MailboxTests(unittest.TestCase):
    def setUp(self):
        def mock(target, **kwargs):
            patcher = patch(target, **kwargs)
            self.addCleanup(patcher.stop)
            return patcher.start()

        for name in ("socket.socket", "socket.getaddrinfo", "credentials.load_credentials",
                     "credentials.save_credentials"):
            mock(name, side_effect=AssertionError("Live access forbidden in offline tests"))
        self.imap_factory = mock("mailbox163.IMAPClient", autospec=True)
        self.smtp_factory = mock("mailbox163.smtplib.SMTP_SSL", autospec=True)
        self.imap = self.imap_factory.return_value
        self.smtp = self.smtp_factory.return_value
        self.imap.has_capability.return_value = True
        self.imap.select_folder.return_value = {b"UIDVALIDITY": 21}
        self.account = SimpleNamespace(email="offline@163.com", code="fake-only", allow_send=False)

    def tearDown(self):
        for entry in self.imap.select_folder.call_args_list:
            self.assertIs(entry.kwargs.get("readonly"), True)
        for entry in self.imap.fetch.call_args_list:
            for field in entry.args[1]:
                self.assertTrue(field in ("FLAGS", "RFC822.SIZE") or field.startswith("BODY.PEEK["))
        for name in ("add_flags", "remove_flags", "set_flags", "delete_messages", "expunge"):
            getattr(self.imap, name).assert_not_called()

    def assert_secure(self, context):
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_login_identifies_client_before_read_only_selection(self):
        mail.check_login(self.account)
        self.imap_factory.assert_called_once_with(
            "imap.163.com", port=993, ssl=True, ssl_context=ANY, use_uid=True, timeout=ANY)
        self.assert_secure(self.imap_factory.call_args.kwargs["ssl_context"])
        self.assertEqual(self.imap.method_calls, [
            call.login(self.account.email, self.account.code),
            call.has_capability("ID"), call.id_(ANY),
            call.select_folder("INBOX", readonly=True), call.logout(),
        ])
        self.assertTrue(self.imap.id_.call_args.args[0]["name"])
        self.smtp_factory.assert_not_called()

    def test_smtp_login_when_enabled_does_not_send(self):
        self.imap.has_capability.return_value = False
        self.account.allow_send = True
        mail.check_login(self.account)
        self.imap.id_.assert_not_called()
        self.smtp_factory.assert_called_once_with(
            "smtp.163.com", port=465, context=ANY, timeout=ANY, local_hostname=ANY)
        self.assert_secure(self.smtp_factory.call_args.kwargs["context"])
        self.assertEqual(self.smtp.method_calls, [
            call.login(self.account.email, self.account.code), call.quit(), call.close(),
        ])

    def test_unsafe_login_is_redacted_and_disconnected(self):
        self.imap.login.side_effect = mail.LoginError("Unsafe Login " + self.account.code)
        self.imap.logout.side_effect = OSError()
        with self.assertRaises(mail.LoginError) as caught:
            mail.check_login(self.account)
        self.imap.shutdown.assert_called_once_with()
        self.imap.select_folder.assert_not_called()
        text = mail.explain_error(caught.exception)
        self.assertNotIn(self.account.code, text)
        self.assertIn("安全", text)

    def test_folders(self):
        self.imap.list_folders.return_value = [
            ((b"\\NoSelect",), "/", "分类"), ((), "/", "分类/招聘"),
        ]
        self.assertEqual(mail.folders(self.account), [
            {"name": "分类", "selectable": False}, {"name": "分类/招聘", "selectable": True},
        ])

    def test_search_chinese_combined_filters_and_header_pagination(self):
        self.imap.search.return_value = [4, 9, 7, 2]
        self.imap.fetch.return_value = {
            4: {b"FLAGS": (b"\\Seen",), b"RFC822.SIZE": 33,
                b"BODY[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]": b"Subject: Old\r\n\r\n"},
            7: {b"FLAGS": (), b"RFC822.SIZE": 99,
                b"BODY[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]":
                    b"Subject: =?utf-8?b?5L2g5aW9?=\r\nFrom: hr@example.org\r\n\r\n"},
        }
        result = mail.search_messages(
            self.account, "收件", 2, 1, subject="招聘", sender="hr@example.org",
            recipient="user@example.org", text="面试", since="2026-02-01", before="2026-03-01")
        self.imap.select_folder.assert_called_once_with("收件", readonly=True)
        self.imap.search.assert_called_once_with([
            "SUBJECT", "招聘", "FROM", "hr@example.org", "TO", "user@example.org", "TEXT", "面试",
            "SINCE", dt.date(2026, 2, 1), "BEFORE", dt.date(2026, 3, 1),
        ], charset="UTF-8")
        self.imap.fetch.assert_called_once_with([7, 4], [
            "FLAGS", "RFC822.SIZE", "BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]"])
        self.assertEqual(result["uidvalidity"], 21)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["next_offset"], 3)
        self.assertEqual([(row["uid"], row["subject"], row["size_bytes"], row["unread"])
                          for row in result["messages"]], [(7, "你好", 99, True), (4, "Old", 33, False)])

    def test_empty_search_and_disappearing_uid(self):
        self.imap.search.return_value = []
        result = mail.search_messages(self.account, "INBOX", 10, 0)
        self.imap.search.assert_called_once_with(["ALL"], charset=None)
        self.imap.fetch.assert_not_called()
        self.assertEqual(result["messages"], [])
        self.assertIsNone(result["next_offset"])
        self.imap.search.return_value = [17]
        self.imap.fetch.return_value = {}
        result = mail.search_messages(self.account, "INBOX", 10, 0, unread_only=True)
        self.imap.search.assert_called_with(["UNSEEN"], charset=None)
        self.assertEqual(result["messages"], [])
        self.assertIsNone(result["next_offset"])

    def test_invalid_search_inputs(self):
        for kwargs in ({"subject": "a\r\nb"}, {"sender": "\x00"}, {"text": "x" * 257},
                       {"before": "2026-02-30"}, {"since": "2026-02-01", "before": "2026-02-01"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(mail.MailError):
                mail.search_messages(self.account, "INBOX", 10, 0, **kwargs)
        with self.assertRaises(mail.MailError):
            mail.search_messages(self.account, "INBOX\n", 10, 0)
        self.imap_factory.assert_not_called()

    def test_paginated_body_only_after_size_check(self):
        data = "Content-Type: text/plain; charset=utf-8\r\n\r\n面试时间安排".encode()
        self.imap.fetch.side_effect = [
            {7: {b"RFC822.SIZE": len(data)}}, {7: {b"BODY[]": data}},
        ]
        result = mail.read_message(self.account, "INBOX", 7, 21, max_chars=2, offset=2)
        self.assertEqual(self.imap.fetch.call_args_list, [
            call([7], ["RFC822.SIZE"]), call([7], ["BODY.PEEK[]"]),
        ])
        self.assertEqual(result["uid"], 7)
        self.assertEqual(result["body"], "时间")
        self.assertEqual(result["next_offset"], 4)
        self.assertTrue(result["truncated"])

    def test_reject_stale_uid_missing_mail_and_oversized_mail(self):
        with self.assertRaises(mail.MailError):
            mail.read_message(self.account, "INBOX", 7, 20, 100, 0)
        self.imap.fetch.assert_not_called()
        for response in ({}, {7: {b"RFC822.SIZE": mail.MAX_MESSAGE + 1}}):
            self.imap.fetch.reset_mock()
            self.imap.fetch.return_value = response
            with self.assertRaises(mail.MailError):
                mail.read_message(self.account, "INBOX", 7, 21, 100, 0)
            self.imap.fetch.assert_called_once_with([7], ["RFC822.SIZE"])

    def test_read_only_account_cannot_send(self):
        with self.assertRaises(mail.MailError):
            mail.build_message(self.account, "to@example.org", "主题", "正文")
        with self.assertRaises(mail.MailError):
            mail.send_confirmed(self.account, None)
        self.smtp_factory.assert_not_called()

    def test_send_rejects_multiple_recipients_controls_and_oversize_inputs(self):
        self.account.allow_send = True
        to = "to@example.org"
        for recipient in ("A <to@example.org>", "a@example.org,b@example.org", "a@b",
                          "a..b@example.org", "a" * 65 + "@example.org", "a@-example.org",
                          "to@example.org\r\nBcc: b@example.org", "to@example.org\n"):
            with self.subTest(recipient=recipient), self.assertRaises(mail.MailError):
                mail.build_message(self.account, recipient, "通知", "正文")
        for subject in (" ", "a\nBcc: b@example.org", "a\u202eb", "a" * 201):
            with self.assertRaises(mail.MailError):
                mail.build_message(self.account, to, subject, "正文")
        for body in (" ", "a\x00b", "x" * 30001):
            with self.assertRaises(mail.MailError):
                mail.build_message(self.account, to, "通知", body)
        self.smtp_factory.assert_not_called()

    def test_send_single_plain_text_recipient(self):
        self.account.allow_send = True
        to = "test+tag@example.org"
        msg = mail.build_message(self.account, to, "确认", "你好\n谢谢")
        self.assertEqual(msg["From"], self.account.email)
        self.assertEqual(msg.get_content_type(), "text/plain")
        self.assertEqual(msg.get_content().strip(), "你好\n谢谢")
        self.smtp_factory.assert_not_called()
        result = mail.send_confirmed(self.account, msg)
        self.smtp.send_message.assert_called_once_with(msg, from_addr=self.account.email, to_addrs=[to])
        self.assertTrue(result["accepted_by_smtp"])
        self.assertEqual(result["message_id"], str(msg["Message-ID"]))

    def test_send_failure_does_not_retry_or_leak_server_text(self):
        self.account.allow_send = True
        msg = mail.build_message(self.account, "to@example.org", "确认", "你好")
        for error in (smtplib.SMTPDataError(550, self.account.code.encode()),
                      smtplib.SMTPServerDisconnected(self.account.code)):
            self.smtp.reset_mock()
            self.smtp.send_message.side_effect = error
            with self.assertRaises(mail.MailError) as caught:
                mail.send_confirmed(self.account, msg)
            self.assertNotIn(self.account.code, mail.explain_error(caught.exception))
            self.smtp.send_message.assert_called_once()
            self.smtp.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
