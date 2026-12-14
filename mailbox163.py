"""Personal 163.com mail. All mailbox selections use read-only EXAMINE."""
import datetime as dt
import re
import smtplib
import ssl
from contextlib import contextmanager, suppress
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError

from credentials import Credentials
from mail_content import parse_headers, parse_message

TIMEOUT = 12
MAX_MESSAGE = 25 * 1024 * 1024
HEADER = "BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]"


class MailError(Exception):
    """Only fixed, user-safe text may be passed to this exception."""


class DeliveryUnknown(MailError):
    """A disconnect after SMTP DATA does not prove rejection."""


def explain_error(exc):
    if isinstance(exc, MailError):
        return str(exc)
    if isinstance(exc, ssl.SSLError):
        return "TLS 连接验证失败。请检查系统时间、证书和网络。"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "SMTP 登录失败。请检查 IMAP/SMTP 服务和客户端授权码。"
    if isinstance(exc, (LoginError, IMAPClientError)) and "unsafe login" in str(exc).lower():
        return "网易限制了此次登录。请登录网页版查看安全提醒，完成安全验证后再试。"
    if isinstance(exc, LoginError):
        return "IMAP 登录失败。请检查完整的 @163.com 地址、IMAP/SMTP 服务和客户端授权码。"
    if isinstance(exc, IMAPClientError):
        return "网易 IMAP 请求失败。请检查文件夹名称、搜索条件和网页登录安全提醒。"
    if isinstance(exc, smtplib.SMTPException):
        return "网易 SMTP 请求失败。请检查发信权限和收件地址。"
    if isinstance(exc, OSError):
        return "无法连接网易邮箱或连接超时。请检查网络和 IMAP/SMTP 服务。"
    return "操作未完成。请先运行本机授权程序，检查配置和邮件格式。"


def tls_context():
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


@contextmanager
def imap_session(account: Credentials):
    client = IMAPClient("imap.163.com", port=993, ssl=True, ssl_context=tls_context(),
                        use_uid=True, timeout=TIMEOUT)
    try:
        client.login(account.email, account.code)
        # NetEase can refuse EXAMINE without the RFC 2971 client identification.
        if client.has_capability("ID"):
            client.id_({"name": "Mail163MCP", "version": "1.0", "vendor": "Personal"})
        yield client
    finally:
        try:
            client.logout()
        except Exception:
            with suppress(Exception):
                client.shutdown()


@contextmanager
def smtp_session(account: Credentials):
    if not account.allow_send:
        raise MailError("发信已关闭。可在本机授权窗口开启人工确认发信。")
    smtp = smtplib.SMTP_SSL("smtp.163.com", port=465, context=tls_context(),
                            timeout=TIMEOUT, local_hostname="localhost")
    try:
        smtp.login(account.email, account.code)
        yield smtp
    finally:
        with suppress(Exception):
            smtp.quit()
        smtp.close()


def check_login(account: Credentials):
    with imap_session(account) as client:
        client.select_folder("INBOX", readonly=True)
    if account.allow_send:
        with smtp_session(account):
            pass  # Authentication only. Never send test mail.


def folders(account):
    with imap_session(account) as client:
        return [{"name": name, "selectable": b"\\noselect" not in [f.lower() for f in flags]}
                for flags, _, name in client.list_folders()]


def single_line(value, limit=256):
    if (not value.strip() or len(value) > limit or
            re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]", value)):
        raise MailError("参数不能为空、过长或包含换行和控制字符。")
    return value


def search_criteria(subject="", sender="", recipient="", text="", since="", before="",
                    unread_only=False):
    args = []
    for field, value in [("SUBJECT", subject), ("FROM", sender), ("TO", recipient), ("TEXT", text)]:
        if value:
            args.extend([field, single_line(value)])
    for field, value in [("SINCE", since), ("BEFORE", before)]:
        if value:
            try:
                args.extend([field, dt.date.fromisoformat(value)])
            except ValueError:
                raise MailError("日期请用 YYYY-MM-DD。") from None
    if since and before and since >= before:
        raise MailError("起始日期必须早于结束日期。")
    if unread_only:
        args.append("UNSEEN")
    return args or ["ALL"]


def search_messages(account, folder, limit, offset, **filters):
    folder = single_line(folder)
    criteria = search_criteria(**filters)
    charset = "UTF-8" if any(isinstance(v, str) and not v.isascii() for v in criteria) else None
    with imap_session(account) as client:
        info = client.select_folder(folder, readonly=True)
        uids = sorted(client.search(criteria, charset=charset), reverse=True)
        page = uids[offset:offset + limit]
        rows = client.fetch(page, ["FLAGS", "RFC822.SIZE", HEADER]) if page else {}
    messages = []
    for uid in page:
        row = rows.get(uid)
        if not row:  # Moved or expunged since SEARCH.
            continue
        raw = next((v for k, v in row.items() if k.startswith(b"BODY[HEADER")), b"")
        messages.append({"uid": uid, "unread": b"\\seen" not in
                         [f.lower() for f in row.get(b"FLAGS", ())],
                         "size_bytes": row.get(b"RFC822.SIZE"), **parse_headers(raw)})
    return {"folder": folder, "uidvalidity": info.get(b"UIDVALIDITY"), "total": len(uids),
            "messages": messages, "next_offset": offset + limit if offset + limit < len(uids) else None}


def read_message(account, folder, uid, uidvalidity, max_chars, offset):
    with imap_session(account) as client:
        info = client.select_folder(single_line(folder), readonly=True)
        current = info.get(b"UIDVALIDITY")
        if uidvalidity is not None and current != uidvalidity:
            raise MailError("文件夹标识已变化，请重新搜索后再读取。")
        size = client.fetch([uid], ["RFC822.SIZE"]).get(uid, {}).get(b"RFC822.SIZE")
        if not size:
            raise MailError("未找到邮件，请检查文件夹和 UID 后重新搜索。")
        if size > MAX_MESSAGE:
            raise MailError("整封邮件超过 25 MiB，请在网页版查看。")
        data = client.fetch([uid], ["BODY.PEEK[]"]).get(uid, {}).get(b"BODY[]")
    if not data:
        raise MailError("未取到正文，请重新搜索并检查 UID。")
    try:
        return {"folder": folder, "uid": uid, "uidvalidity": current,
                **parse_message(data, max_chars=max_chars, offset=offset)}
    except (ValueError, RecursionError):
        raise MailError("邮件格式或大小超出可解析范围，请用网页版查看。") from None


def build_message(account, to, subject, body, *, draft=False):
    if not draft and not account.allow_send:
        raise MailError("发信已关闭。可在本机授权窗口开启人工确认发信。")
    # Only one plain ASCII address. Never accept display names or extra envelopes.
    if not re.fullmatch(r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@"
                        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[a-zA-Z]{2,63}",
                        to) or len(to) > 254 or len(to.split("@")[0]) > 64:
        raise MailError("请填写一个标准收件邮箱地址，不含姓名、空格或分隔符。")
    if not body.strip() or len(body) > 30000 or re.search(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", body):
        raise MailError("正文不能为空，最多 30000 字，请使用普通文本和 LF 换行。")
    msg = EmailMessage()
    msg["From"], msg["To"] = account.email, to
    msg["Subject"] = single_line(subject, 200)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="163.com")
    msg.set_content(body, charset="utf-8", cte="base64")
    return msg


def send_confirmed(account, message):
    with smtp_session(account) as client:
        try:
            client.send_message(message, from_addr=account.email, to_addrs=[str(message["To"])])
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException):
            raise MailError("SMTP 服务器拒绝投递，请检查收件人和网页端安全提示。") from None
        except Exception:
            raise DeliveryUnknown("投递状态不确定，请先核实是否已发送，勿自动重试。") from None
    return {"accepted_by_smtp": True, "message_id": str(message["Message-ID"])}
