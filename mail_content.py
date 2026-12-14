"""Read-only MIME to plain text. No resources are fetched or written to disk."""

import re
from email import policy
from email.errors import HeaderParseError
from email.header import decode_header
from email.message import Message
from email.parser import BytesHeaderParser, BytesParser
from html.parser import HTMLParser

MAX_RAW_BYTES = 25 * 1024 * 1024
MAX_PAGE = 32_000
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def _text(data: bytes, charset: str | None) -> str:
    encoding = (charset or "").lower().replace("_", "-")
    if encoding in {"gbk", "gb2312", "gb-2312", "cp936", "x-gbk"}:
        encoding = "gb18030"
    if encoding in {"utf-8", "utf8"}:
        encoding = "utf-8-sig"
    # Do not let arbitrary MIME charset values select a non-text codec.
    for name in (encoding, "utf-8-sig", "gb18030"):
        if not re.fullmatch(r"utf-?(?:8(?:-sig)?|16(?:le|be)?)|gb18030|big5(?:hkscs)?|"
                            r"iso-?8859-\d{1,2}|windows-125\d|cp125\d|iso-2022-jp|"
                            r"shift-jis|euc-(?:jp|kr)", name):
            continue
        try:
            return data.decode(name)
        except (UnicodeError, LookupError):
            pass
    return data.decode("utf-8", "replace")


class _MailPolicy(policy.Compat32):
    def header_source_parse(self, sourcelines):
        name, value = super().header_source_parse(sourcelines)
        # Recover unencoded 8-bit filenames before compat32 replaces their bytes.
        if not value.isascii():
            value = _text(value.encode("utf-8", "surrogateescape"), None)
        return name, value


def _header(value: str, limit: int = 1024) -> str:
    value = value[:8192]
    if "=?" in value:
        try:
            # decode_header converts unencoded words back to bytes via Latin-1.
            words = decode_header(value.encode("utf-8").decode("latin-1"))
            value = "".join(_text(chunk if isinstance(chunk, bytes) else chunk.encode("latin-1"),
                                  charset) for chunk, charset in words)
        except (HeaderParseError, ValueError, UnicodeError):
            pass
    return " ".join(_CONTROLS.sub("", value).split())[:limit]


def _fields(message: Message, include_cc: bool = False) -> dict:
    result = dict.fromkeys(("subject", "from", "to", "date", "message_id"), "")
    if include_cc:
        result["cc"] = ""
    for name, value in message.raw_items():
        key = name.lower().replace("-", "_")
        if key in result and not result[key]:
            result[key] = _header(value)
    return result


def parse_headers(raw: bytes) -> dict:
    """Decode only the headers requested by the list/search tools."""
    return _fields(BytesHeaderParser(policy=_MailPolicy()).parsebytes(raw))


class _PlainHTML(HTMLParser):
    _ignore = set("script style head title template noscript svg iframe object canvas".split())
    _blocks = set("address article br div hr li p pre section table tr h1 h2 h3 h4 h5 h6".split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        if tag == "body" and self.ignored == ["head"]:
            self.ignored.clear()
        if tag in self._ignore:
            self.ignored.append(tag)
        elif not self.ignored:
            if tag in self._blocks:
                self.chunks.append("\n")
            elif tag in {"td", "th"}:
                self.chunks.append(" ")

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
        elif tag in self._blocks:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.ignored:
            self.chunks.append(data)

    def extract(self, html: str) -> str:
        # Python 3.10 raises AssertionError on unrecognized marked sections.
        self.feed(html.replace("<![", "<! "))
        self.close()
        return "\n".join(line.strip() for line in "".join(self.chunks).splitlines() if line.strip())


def _parse_mime(raw: bytes) -> Message:
    if len(raw) > MAX_RAW_BYTES:
        raise ValueError("邮件超过解析大小限制")
    count = 0

    class LimitedPart(Message):
        depth = 0

        def __init__(self, **kwargs):
            nonlocal count
            count += 1
            if count > 500:
                raise ValueError("邮件分段过多")
            super().__init__(**kwargs)

        def attach(self, payload):
            if self.depth >= 24:
                raise ValueError("邮件嵌套过深")
            payload.depth = self.depth + 1
            super().attach(payload)

    return BytesParser(policy=_MailPolicy(message_factory=LimitedPart)).parsebytes(raw)


def _body(part: Message, attachments: list) -> tuple[int, str]:
    """Score plain text above HTML inside multipart/alternative."""
    mime = part.get_content_type()
    name = part.get_filename()
    if name is None and part.get_content_disposition() != "attachment":
        if part.is_multipart() and part.get_content_maintype() == "multipart":
            children = [_body(child, attachments) for child in part.get_payload()]
            if mime == "multipart/alternative":
                return max(children, key=lambda entry: entry[0], default=(0, ""))
            return (max((rank for rank, _ in children), default=0),
                    "\n\n".join(text for _, text in children if text))
        if mime in ("text/plain", "text/html"):
            data = part.get_payload(decode=True) or b""
            text = _text(data, part.get_content_charset())
            if mime == "text/html":
                text = _PlainHTML().extract(text)
            text = _CONTROLS.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()
            return ((2 if mime == "text/plain" else 1), text) if text else (0, "")

    # An encapsulated message is a single attachment, never part of the body.
    if part.is_multipart():
        size = sum(len(child.as_bytes(policy=policy.compat32.clone(linesep="\r\n")))
                   for child in part.get_payload())
    else:
        size = len(part.get_payload(decode=True) or b"")
    attachments.append({"index": len(attachments) + 1, "filename": _header(name or "", 255),
                        "content_type": _header(mime, 128), "size_bytes": size})
    return 0, ""


def parse_message(raw: bytes, max_chars: int = 8000, offset: int = 0) -> dict:
    """Offset and page size count Unicode characters, not encoded bytes."""
    if not 1 <= max_chars <= MAX_PAGE or offset < 0:
        raise ValueError("正文分页参数超出范围")
    message = _parse_mime(raw)
    attachments = []
    _, text = _body(message, attachments)
    end = offset + max_chars
    return {
        **_fields(message, include_cc=True),
        "body": text[offset:end],
        "truncated": end < len(text),
        "next_offset": end if end < len(text) else None,
        "attachments": attachments,
    }
