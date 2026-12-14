"""No network, account data, or real mail is used here."""

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import mailbox163 as mail
from replies import find_replies


def _row(sender="sender@example.org", subject="Re: 项目进度", extra="", when="2026-12-09T10:00:00+08:00"):
    raw = (f"From: Name <{sender}>\r\nSubject: {subject}\r\n{extra}\r\n\r\n").encode()
    row = {b"BODY[HEADER.FIELDS (FROM SUBJECT REFERENCES)]": raw}
    if when:
        row[b"INTERNALDATE"] = dt.datetime.fromisoformat(when)
    return row


class ReplyTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.getaddrinfo", "credentials.load_credentials"):
            guard = patch(target, side_effect=AssertionError("No live data"))
            guard.start()
            self.addCleanup(guard.stop)
        mock = patch.object(mail, "imap_session")
        self.session = mock.start()
        self.addCleanup(mock.stop)
        self.client = self.session.return_value.__enter__.return_value
        self.client.select_folder.return_value = {b"UIDVALIDITY": 44}
        self.account = SimpleNamespace(email="test@163.com")
        self.sent = [
            {"id": "a", "recipient": "sender@example.org", "subject": "项目进度",
             "message_id": "<first@163.com>", "sent_at": "2026-12-07T20:00:00Z"},
            {"id": "b", "recipient": "sender@example.org", "subject": "其他主题",
             "message_id": "<second@163.com>", "sent_at": "2026-12-09T09:00:00+08:00"},
        ]

    def scan(self, rows, **kwargs):
        self.client.search.return_value = list(rows)
        self.client.fetch.side_effect = lambda page, _fields: {
            uid: rows[uid] for uid in page if rows[uid] is not None
        }
        return find_replies(self.account, self.sent, **kwargs)

    def test_thread_links_and_peek(self):
        result = self.scan({
            1: _row("diff@example.org", "另一个主题",
                    "References: <first@163.com>\r\n <second@163.com>"),
            2: _row(extra="In-Reply-To: <first@163.com>\r\nReferences: <second@163.com>"),
            3: _row("stranger@example.org", extra="References: <prefix-first@163.com>"),
        })
        self.client.select_folder.assert_called_once_with("INBOX", readonly=True)
        self.client.search.assert_called_once_with(["SINCE", dt.date(2026, 12, 8)])
        page, fields = self.client.fetch.call_args.args
        self.assertEqual(page, [3, 2, 1])
        self.assertEqual(len(fields), 2)
        self.assertEqual(fields[0], "INTERNALDATE")
        self.assertTrue(fields[1].startswith("BODY.PEEK[HEADER.FIELDS ("))
        self.assertIn("IN-REPLY-TO REFERENCES", fields[1])
        self.assertEqual([(h["uid"], h["sent_id"], h["match"]) for h in result["hits"]],
                         [(2, "a", "in_reply_to"), (1, "b", "references")])
        self.assertEqual(result["hits"][0]["uidvalidity"], 44)
        self.assertEqual(result["summary"], {"possible_reply": 2})

    def test_sender_subject_and_low_confidence(self):
        result = self.scan({
            1: _row("Sender@Example.ORG", "回复：Re[2]:   项目进度"),
            2: _row(subject="新主题"),
            3: _row("unrelated@example.org"),
            4: _row("test@163.com", extra="In-Reply-To: <first@163.com>"),
        })
        a, b = result["hits"]
        self.assertEqual((a["match"], a["sent_id"]), ("sender_subject", "a"))
        self.assertIn("待核验", a["reason"])
        self.assertEqual((b["match"], b["sent_id"]), ("sender_only", "b"))
        self.assertEqual(b["kind"], "same_sender")
        self.assertEqual(b["candidate_count"], 2)

    def test_filter_old_messages_and_fallback_date(self):
        result = self.scan({
            1: _row(extra="In-Reply-To: <first@163.com>", when="2026-12-07T19:59:59+00:00"),
            2: _row(extra="Date: Wed, 9 Dec 2026 02:00:00 +0000", when=None),
            3: _row(extra="Date: invalid", when=None),
            4: None,
        })
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(len(result["hits"]), 1)
        self.assertEqual(result["hits"][0]["time_source"], "Date")
        self.assertEqual(result["hits"][0]["received_at"], "2026-12-09T10:00:00+08:00")

    def test_auto_reply_bounce_and_delivery_report(self):
        rows = {
            1: _row(extra="Auto-Submitted: auto-replied\r\nIn-Reply-To: <first@163.com>"),
            2: _row(subject="自动回复：项目进度"),
            3: _row("mailer-daemon@example.org", "退信", "X-Failed-Recipients: sender@example.org"),
            4: _row("postmaster@example.org", "Delivery Status Notification",
                    "Original-Message-ID: <first@163.com>\r\nContent-Type: multipart/report;"
                    " report-type=delivery-status"),
            5: _row("postmaster@example.org", "退信", "X-Failed-Recipients: other@example.org"),
        }
        result = self.scan(rows)
        self.assertEqual(result["summary"], {"automatic": 2, "delivery_failure": 1, "delivery_notice": 1})
        by_uid = {r["uid"]: r for r in result["hits"]}
        self.assertEqual(by_uid[3]["match"], "failed_recipient")
        self.assertEqual(by_uid[4]["match"], "original_message_id")

    def test_scan_cap_and_result_limit(self):
        rows = {uid: _row(subject="不同") for uid in range(59)}
        rows[8] = _row(extra="In-Reply-To: <second@163.com>")
        result = self.scan(rows, scan_limit=51, limit=1, since="2026-12-09", folder="工作")
        self.client.search.assert_called_once_with(["SINCE", dt.date(2026, 12, 9)])
        self.assertEqual(self.client.fetch.call_count, 2)
        self.assertTrue(result["scan_truncated"])
        self.assertTrue(result["results_truncated"])
        self.assertEqual((result["scanned"], result["total"]), (51, 59))
        self.assertEqual(len(result["hits"]), 1)
        self.assertEqual(result["hits"][0]["uid"], 8)
        self.assertEqual(result["hits"][0]["folder"], "工作")

    def test_validation_and_no_history(self):
        for kwargs in ({"limit": 0}, {"scan_limit": 1001}, {"since": "bad"}, {"folder": "\n"}):
            with self.assertRaises(mail.MailError):
                find_replies(self.account, self.sent, **kwargs)
        result = find_replies(self.account, [])
        self.assertEqual(result["hits"], [])
        self.session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
