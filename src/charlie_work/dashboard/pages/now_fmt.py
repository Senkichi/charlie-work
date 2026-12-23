from __future__ import annotations

import hashlib
import re
from datetime import datetime
from html import escape
from urllib.parse import quote, urlencode

from .routes import routed


def esc(value: object) -> str:
    return escape(str(value), quote=True)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "x"


def short_repo(key: str) -> str:
    return key.rsplit("/", 1)[-1] or key


_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def valid_slug(key: str) -> bool:
    return _SLUG.fullmatch(key) is not None and all(p.strip(".") for p in key.split("/"))


def repo_url(key: str, **query: str) -> str | None:
    if not valid_slug(key):
        return None
    base = "/repo/" + quote(key, safe="/")
    return f"{base}?{urlencode(query)}" if query else base


def issue_url(repo: str, number: int) -> str | None:
    if not valid_slug(repo):
        return None
    return f"/issue/{quote(repo, safe='/')}/{int(number)}"


def pr_url(repo: str, number: int) -> str | None:
    if not valid_slug(repo):
        return None
    return f"/pr/{quote(repo, safe='/')}/{int(number)}"


_CORRELATION_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def valid_correlation_id(value: str) -> bool:
    return isinstance(value, str) and _CORRELATION_ID.fullmatch(value) is not None


def pass_url(repo: str, correlation_id: str) -> str | None:
    if not valid_slug(repo) or not valid_correlation_id(correlation_id):
        return None
    return f"/pass/{quote(repo, safe='/')}/{quote(correlation_id, safe='')}"


def flow_url(stage: str) -> str:
    return f"/flow/{slug(stage)}"


def link(href: str | None, text: object, cls: str = "n", title: str | None = None) -> str:
    tip = f' title="{esc(title)}"' if title else ""
    href = routed(href)
    if href is None:
        return f'<span class="{esc(cls)}"{tip}>{esc(text)}</span>'
    return f'<a class="{esc(cls)}" href="{esc(href)}"{tip}>{esc(text)}</a>'


def cap_text(cap: int | None, *, compact: bool = False) -> str:
    if cap is None:
        return "?" if compact else "cap ?"
    if cap == 0:
        return "∞" if compact else "no cap"
    return esc(cap)


def local_time(moment: datetime) -> str:
    return (
        f'<time class="js-local" datetime="{esc(moment.isoformat())}">'
        f"{esc(moment.astimezone().strftime('%H:%M:%S'))}</time>"
    )


def age(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def age_compact(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 3600:
        return f"{max(1, s // 60)}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def stable_id(prefix: str, *parts: object) -> str:
    digest = hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:10]}"


def fmt_float(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")
