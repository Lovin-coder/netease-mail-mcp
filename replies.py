"""Read-only reply discovery from local outgoing records and IMAP headers."""

import datetime as dt
import re
import unicodedata
from collections import Counter, defaultdict
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parsedate_to_datetime

import mailbox163 as mail
from mail_content import parse_headers


_CN = dt.timezone(dt.timedelta(hours=8))
_HEADER = ("BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES "
           "ORIGINAL-MESSAGE-ID AUTO-SUBMITTED X-AUTOREPLY X-AUTORESPOND PRECEDENCE "
           "CONTENT-TYPE X-FAILED-RECIPIENTS)]")
_PREFIX = re.compile(r"^(?:re|回复|答复|回覆|復信|回复邮件|aw|sv)(?:\[\d+\])?\s*:\s*")
_FAILURE = re.compile(r"退信|投递失败|发送失败|无法送达|未能送达|无法投递|未送达|"
                      r"undeliver(?:ed|able)|delivery (?:failed|failure)|returned mail|"
                      r"delivery status notification\s*\(failure\)|mail delivery failed", re.I)
_AUTOMATIC = re.compile(r"^(?:自动回复|自动回覆|外出自动答复|外出回复|自动答复|自动回信|"
                        r"auto(?:matic)?[ -]?(?:reply|response)|out of (?:the )?office|"
                        r"vacation (?:reply|response))", re.I)
_REASONS = {
    "in_reply_to": "In-Reply-To 与发送记录的 Message-ID 一致",
    "references": "References 包含发送记录的 Message-ID，属于相关会话",
    "original_message_id": "Original-Message-ID 与发送记录的 Message-ID 一致",
    "failed_recipient": "退信头 X-Failed-Recipients 含原收件地址，具体邮件待核验",
    "sender_subject": "发件地址与原收件地址一致，去回复前缀后主题一致，待核验",
    "sender_only": "仅发件地址与原收件地址一致，可能无关，待核验",
}


def _subject(value):
    value = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    while match := _PREFIX.match(value):
        value = value[match.end():]
    return value


def _kind(headers, sender, subject, match):
    content = str(headers.get("Content-Type", "")).casefold()
    if headers.get("X-Failed-Recipients") or _FAILURE.search(subject):
        return "delivery_failure"
    if (sender.partition("@")[0] in {"postmaster", "mailer-daemon"}
            or "delivery-status" in content or "disposition-notification" in content
            or re.match(r"delivery status notification|已读回执|投递状态通知", subject, re.I)):
        return "delivery_notice"
    auto = str(headers.get("Auto-Submitted", "no")).partition(";")[0].strip().casefold()
    if (auto != "no" or headers.get("X-Autoreply") or headers.get("X-Autorespond")
            or str(headers.get("Precedence", "")).strip().casefold() in {"bulk", "list", "junk"}
            or _AUTOMATIC.match(subject)):
        return "automatic"
    return "same_sender" if match == "sender_only" else "possible_reply"


def _index(sent):
    by_id, by_address = {}, defaultdict(list)
    for item in sent:
        when = dt.datetime.fromisoformat(item["sent_at"].replace("Z", "+00:00")).astimezone(_CN)
        entry = (when.replace(microsecond=0), item)
        if item.get("message_id"):
            by_id[item["message_id"].strip()] = entry
        by_address[item["recipient"].strip().casefold()].append(entry)
    for entries in by_address.values():
        entries.sort(key=lambda entry: entry[0], reverse=True)
    return by_id, by_address


def _match(headers, sender, subject, received, by_id, by_address):
    # The last reference is normally closest to this message in the thread.
    for name in ("In-Reply-To", "References", "Original-Message-ID"):
        for field in reversed(headers.get_all(name, [])):
            for mid in reversed(re.findall(r"<[^<>\s]+>", str(field))):
                entry = by_id.get(mid)
                if entry and entry[0] <= received:
                    return name.lower().replace("-", "_"), entry[1], 1
    for _, address in getaddresses(headers.get_all("X-Failed-Recipients", [])):
        failed = [item for when, item in by_address.get(address.casefold(), []) if when <= received]
        if failed:
            return "failed_recipient", failed[0], len(failed)
    same = [item for when, item in by_address.get(sender, []) if when <= received]
    if same:
        similar = [item for item in same if subject and subject == _subject(item["subject"])]
        if similar:
            return "sender_subject", similar[0], len(similar)
        return "sender_only", same[0], len(same)
    return None


def _inspect(row, own_address, indexes):
    raw = next((v for k, v in row.items() if k.startswith(b"BODY[HEADER")), None)
    if not raw or len(raw) > 128 * 1024:
        raise ValueError("missing or oversized headers")
    fields = parse_headers(raw)
    headers = BytesHeaderParser().parsebytes(raw)
    received = row.get(b"INTERNALDATE")
    source = "INTERNALDATE"
    if received is None:
        # Date is supplied by the sender. Mark it as an estimate, never as server time.
        received = parsedate_to_datetime(fields["date"])
        source = "Date"
    received = received.astimezone(_CN)
    addresses = getaddresses(headers.get_all("From", []))
    sender = addresses[0][1].casefold() if len(addresses) == 1 else ""
    if sender == own_address:
        return None
    subject = _subject(fields["subject"])
    found = _match(headers, sender, subject, received, *indexes)
    if not found:
        return None
    match, record, candidates = found
    return {
        "received_at": received.isoformat(), "time_source": source, "from": fields["from"],
        "subject": fields["subject"], "message_id": fields["message_id"],
        "sent_id": record["id"], "sent_recipient": record["recipient"],
        "sent_subject": record["subject"], "sent_at": record["sent_at"],
        "candidate_count": candidates, "match": match, "reason": _REASONS[match],
        "kind": _kind(headers, sender, subject, match),
    }


def find_replies(account, sent: list[dict], folder="INBOX", since="", limit=30, scan_limit=200) -> dict:
    """Match local records against the newest UIDs without fetching message bodies."""
    folder = mail.single_line(folder)
    if not 1 <= limit <= 100 or not 1 <= scan_limit <= 1000:
        raise mail.MailError("返回数量须为 1–100，扫描上限须为 1–1000。")
    indexes = _index(sent)
    if sent and not since:
        first = min(entries[-1][0] for entries in indexes[1].values())
        since = first.date().isoformat()
    criteria = mail.search_criteria(since=since)
    hits, total, scanned, skipped, validity = [], 0, 0, 0, None
    if sent:
        with mail.imap_session(account) as client:
            client.normalise_times = False
            validity = client.select_folder(folder, readonly=True).get(b"UIDVALIDITY")
            uids = sorted(client.search(criteria), reverse=True)
            total = len(uids)
            for start in range(0, min(scan_limit, total), 50):
                page = uids[start:min(start + 50, scan_limit)]
                rows = client.fetch(page, ["INTERNALDATE", _HEADER])
                for uid in page:
                    scanned += 1
                    try:
                        hit = _inspect(rows.get(uid, {}), account.email.casefold(), indexes)
                    except (ValueError, OverflowError, RecursionError, TypeError, IndexError):
                        skipped += 1
                        continue
                    if hit:
                        hits.append({"uid": uid, "uidvalidity": validity, "folder": folder, **hit})
    # Do not let weaker same-address matches crowd out direct links.
    rank = {name: i for i, name in enumerate(_REASONS)}
    hits.sort(key=lambda hit: rank[hit["match"]])
    return {
        "folder": folder, "uidvalidity": validity, "since": since, "sent_count": len(sent),
        "total": total, "scan_limit": scan_limit, "scanned": scanned, "skipped": skipped,
        "scan_truncated": total > scanned, "results_truncated": len(hits) > limit,
        "summary": dict(Counter(hit["kind"] for hit in hits)), "hits": hits[:limit],
        "limitations": (
            "仅比对本机发送记录与指定文件夹自 since 当天起最新 UID 的邮件头，不读正文。"
            "优先显示邮件头直接关联，再显示地址和主题线索。同类按 UID 降序，多条候选取最近一次。"
            "Date 为发件人提供的估计时间。自动回复、退信、投递通知均为推测。"
            "关联不代表本人回复或招聘进展，未命中也不能排除其他文件夹、更早或缺少关联头的来信。"
            if sent else "本机没有可比对的发送记录，未访问邮箱。"
        ),
    }
