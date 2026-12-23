from __future__ import annotations

from .now_fmt import esc
from .routes import VIEWS, View, live_views


HEAD_BASE = (
    '<meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    '<link rel="icon" href="data:,">'
)


def _view(v: View, current: str) -> str:
    if v.href == current:
        return f'<a href="{esc(v.href)}" aria-current="page" data-go="{v.key}">{esc(v.name)}</a>'
    if v in live_views():
        return f'<a href="{esc(v.href)}" data-go="{v.key}">{esc(v.name)}</a>'
    return f'<span class="soon">{esc(v.name)} <small>(soon)</small></span>'


def views_nav(current: str) -> str:
    return (
        '<nav class="views" aria-label="Views">'
        + "".join(_view(v, current) for v in VIEWS)
        + "</nav>"
    )


THEME_BUTTON = (
    '<button type="button" id="theme-toggle" class="themebtn" '
    'aria-label="Theme: system. Activate to change.">theme: system</button>'
)
