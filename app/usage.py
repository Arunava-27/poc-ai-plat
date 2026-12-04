"""Totals over the request log, for /usage."""
import json
import time


def read_log(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def totals(records):
    return {"requests": len(records),
            "failed": sum(r.get("status") == "error" for r in records),
            "read": sum(r.get("prompt_tokens", 0) for r in records),
            "written": sum(r.get("reply_tokens", 0) for r in records),
            "seconds": sum(r.get("seconds", 0) for r in records)}


def count(requests):
    return f"{requests} request{'' if requests == 1 else 's'}"


def describe(records):
    t = totals(records)
    if not t["requests"]:
        return "no requests"
    text = (f"{count(t['requests'])}, {t['read']:,} tokens read, {t['written']:,} written, "
            f"{duration(t['seconds'])} waiting for the model")
    if t["failed"]:
        text += f", {t['failed']} failed"
    return text


def duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


def since(records, days, now=None):
    """Records from today (days=1) or the last few days."""
    first = time.strftime("%Y-%m-%d", time.localtime((now or time.time()) - (days - 1) * 86400))
    return [r for r in records if str(r.get("time", ""))[:10] >= first]


def bar(share, size=20):
    filled = min(size, max(0, round(share * size)))
    return "#" * filled + "." * (size - filled)
