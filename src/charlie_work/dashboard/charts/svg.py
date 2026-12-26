from __future__ import annotations

from datetime import datetime, tzinfo

from ..pages.now_fmt import esc, fmt_float
from ..timeutil import iso

APPROX_DASH = "4 4"


def num(value: float) -> str:
    text = fmt_float(round(value, 1))
    return "0" if text in ("-0", "") else text


def dash_attr(pattern: str | None) -> str:
    return f' stroke-dasharray="{pattern}"' if pattern else ""


def text(
    x: float, y: float, body: str, cls: str, anchor: str = "start", full: str | None = None
) -> str:
    hover = f"<title>{esc(full)}</title>" if full is not None and full != body else ""
    return (
        f'<text class="{esc(cls)}" x="{num(x)}" y="{num(y)}" text-anchor="{anchor}">'
        f"{hover}{esc(body)}</text>"
    )


def local_label(moment: datetime, tz: tzinfo | None) -> str:
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def time_tag(moment: datetime, tz: tzinfo | None) -> str:
    return f'<time datetime="{esc(iso(moment))}">{esc(local_label(moment, tz))}</time>'


def svg_open(
    width: float, height: float, label: str, cls: str, attrs: dict[str, str] | None = None
) -> str:
    extra = "".join(f' {k}="{esc(v)}"' for k, v in sorted((attrs or {}).items()))
    return (
        f'<svg class="{esc(cls)}"{extra} width="{num(width)}" height="{num(height)}" '
        f'viewBox="0 0 {num(width)} {num(height)}" role="img" aria-label="{esc(label)}">'
    )


def caption(
    title: str,
    window: tuple[datetime, datetime] | None,
    tz: tzinfo | None,
    takeaway: str | None,
    sources: str = "",
) -> str:
    parts = []
    if takeaway:
        parts.append(f'<p class="takeaway">{esc(takeaway)}</p>')
    parts.append(f'<span class="chart-title">{esc(title)}</span>')
    if window is not None:
        parts.append(
            f'<span class="chart-window">{time_tag(window[0], tz)} – '
            f"{time_tag(window[1], tz)} local{sources}</span>"
        )
    return f"<figcaption>{''.join(parts)}</figcaption>"


def empty_figure(title: str, reason: str, cls: str = "chart") -> str:
    return (
        f'<figure class="{esc(cls)} empty-chart"><figcaption>'
        f'<span class="chart-title">{esc(title)}</span></figcaption>'
        f'<p class="empty">{esc(reason)}</p></figure>'
    )
