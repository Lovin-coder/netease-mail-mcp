import unittest
from email.header import Header
from email.message import EmailMessage
from unittest.mock import patch

from mail_content import parse_headers, parse_message


class ContentTests(unittest.TestCase):
    def test_headers_gbk_folded_and_raw(self):
        subject = Header("面试邀请" * 9, "gb2312", maxlinelen=40).encode()
        raw = (f"Subject: {subject}\nFrom: 招聘组 <hr@example.com>\n"
               "To: me@example.com\nMessage-ID: <123@example.com>\n\nignored").encode("gbk")
        self.assertEqual(parse_headers(raw), {
            "subject": "面试邀请" * 9, "from": "招聘组 <hr@example.com>", "date": "",
            "to": "me@example.com", "message_id": "<123@example.com>",
        })

    def test_charsets_and_pagination(self):
        raw = ("Content-Type: text/plain; charset=gb2312\n"
               "Cc: test@example.com\n\n你好😀\r\n成都").encode("gb18030")
        page = parse_message(raw, 3)
        self.assertEqual(page["cc"], "test@example.com")
        self.assertEqual(page["body"], "你好😀")
        self.assertTrue(page["truncated"])
        self.assertEqual(page["next_offset"], 3)
        page = parse_message(raw, 3, page["next_offset"])
        self.assertEqual(page["body"], "\n成都")
        self.assertFalse(page["truncated"])
        self.assertIsNone(page["next_offset"])
        self.assertEqual(parse_message(raw, offset=500)["body"], "")
        for args in [(0, 0), (32_001, 0), (1, -1)]:
            with self.assertRaises(ValueError):
                parse_message(raw, *args)

    def test_unknown_charset(self):
        raw = "Content-Type: text/plain; charset=unknown\n\n通知".encode()
        self.assertEqual(parse_message(raw)["body"], "通知")

    def test_mixed_utf8_and_encoded_words(self):
        raw = ('Subject: 通知 =?utf-8?b?5L2g5aW9?=\r\n'
               'Content-Disposition: attachment; filename="通知.txt"\r\n\r\nsecret').encode()
        self.assertEqual(parse_headers(raw)["subject"], "通知 你好")
        self.assertEqual(parse_message(raw)["attachments"][0]["filename"], "通知.txt")

    def test_alternatives_and_attachments(self):
        msg = EmailMessage()
        msg.set_content("首选文本")
        msg.add_alternative("<p>重复正文</p>", subtype="html")
        msg.add_attachment(b"secret", maintype="text", subtype="plain", filename="附件.txt")
        msg.add_attachment(b"\x00\x01", maintype="image", subtype="png", disposition="inline")
        result = parse_message(msg.as_bytes())
        self.assertEqual(result["body"], "首选文本")
        self.assertEqual(result["attachments"], [
            {"index": 1, "filename": "附件.txt", "content_type": "text/plain", "size_bytes": 6},
            {"index": 2, "filename": "", "content_type": "image/png", "size_bytes": 2},
        ])

    def test_html_fallback_without_external_io(self):
        msg = EmailMessage()
        msg.set_content("   ")
        msg.add_alternative(
            '<head><title>ignore</title></head><body><![unknown]><style>p{}</style>'
            '<script>alert(1)</script><p>你好&amp;再见<br>通知</p>'
            '<img src="https://example.com/track"><iframe>ignore</iframe></body>',
            subtype="html",
        )
        with patch("socket.socket", side_effect=AssertionError("unexpected network call")):
            self.assertEqual(parse_message(msg.as_bytes())["body"], "你好&再见\n通知")

    def test_rfc2047_attachment_and_no_body_exposure(self):
        name = Header("合同.txt", "gb2312").encode()
        raw = (f'Content-Disposition: attachment; filename="{name}"\r\n'
               "Content-Type: text/plain\r\n\r\nprivate").encode()
        result = parse_message(raw)
        self.assertEqual(result["body"], "")
        self.assertEqual(result["attachments"][0]["filename"], "合同.txt")

    def test_encapsulated_message(self):
        outer, inner = EmailMessage(), EmailMessage()
        outer.set_content("外层")
        inner.set_content("隐藏内容")
        outer.add_attachment(inner, filename="邮件.eml")
        result = parse_message(outer.as_bytes())
        self.assertEqual(result["body"], "外层")
        self.assertEqual(result["attachments"][0]["content_type"], "message/rfc822")

    def test_limits(self):
        with patch("mail_content.MAX_RAW_BYTES", 5), self.assertRaises(ValueError):
            parse_message(b"\n\nhello")
        with self.assertRaises(ValueError):
            parse_message(b"Content-Type: message/rfc822\r\n\r\n" * 30 + b"text")
        with self.assertRaises(ValueError):
            parse_message(b"Content-Type: multipart/mixed; boundary=X\n\n"
                          + b"--X\n\nA\n" * 501 + b"--X--\n")


if __name__ == "__main__":
    unittest.main()
