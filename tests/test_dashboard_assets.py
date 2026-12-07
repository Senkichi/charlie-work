"""Static assets and the combined stylesheet for the dashboard theme."""

from __future__ import annotations

import hashlib
import base64
import re

import pytest

from charlie_work.dashboard.theme import (
    base_css,
    generate_css,
    static_asset,
    static_dir_traversable,
    stylesheet,
)

HTMX_SHA384 = "sha384-2OatzQy1H+Zd/IIrjr1TcuDGqLXeHhbooAyJY1KdQMKnr4LZ22k31GBLdYKHmVjg"
# Issue #3315 ci-fleet dedupe: the report scored flagged rows of both
# ASSETS-parametrized tests "equal" to their [VENDORED.md] leaf because every
# row runs identical line coverage -- coverage-equal is not assertion-equal,
# so each row is kept with a comment naming what it asserts that the
# VENDORED.md leaf does not. Removing a leaf id would fail the collect-only
# gate (#1538), whose only waiver is the operator-applied collect-gate-exempt
# label.
ASSETS = (
    # Allowlist-leaf rows: each pins its own name's membership in
    # _asset_index() -- a walk that dropped that name still passes the
    # VENDORED.md leaf. (Unflagged in the resolves test.)
    "base.css",
    "htmx.min.js",
    "VENDORED.md",  # kept leaf in both tests: a root-level packaged file
    # The fonts/ rows assert what the VENDORED.md leaf cannot. In
    # test_asset_resolves_and_is_nonempty: that each vendored payload clears
    # the >1000-byte floor -- the magic-byte, url()-reference and is_file
    # checks elsewhere see presence and headers, not size. In
    # test_every_listed_asset_is_in_the_allowlist: that _walk's
    # recursive descent keys subdirectory children as "fonts/<name>" --
    # VENDORED.md proves only root-level iterdir output.
    "fonts/fraunces-latin-wght-normal.woff2",
    "fonts/fraunces-latin-wght-italic.woff2",
    "fonts/inter-latin-wght-normal.woff2",
    "fonts/OFL-Fraunces.txt",
    "fonts/OFL-Inter.txt",
)


@pytest.mark.parametrize("rel", ASSETS)
def test_asset_resolves_and_is_nonempty(rel: str) -> None:
    assert len(static_asset(rel).read_bytes()) > 1000


def test_woff2_magic_bytes() -> None:
    for rel in ASSETS:
        if rel.endswith(".woff2"):
            assert static_asset(rel).read_bytes()[:4] == b"wOF2"


def test_htmx_matches_published_sri_hash() -> None:
    digest = hashlib.sha384(static_asset("htmx.min.js").read_bytes()).digest()
    assert "sha384-" + base64.b64encode(digest).decode() == HTMX_SHA384
    assert HTMX_SHA384 in static_asset("VENDORED.md").read_text(encoding="utf-8")


# Issue #3315 ci-fleet dedupe: the report scored the flagged rows "equal" to
# one of the two kept leaves because every row runs identical line coverage
# through static_asset's reject guard -- coverage-equal is not assertion-equal.
# The guard rejects via four independent arms -- empty string, a banned char
# ("\\", ":", "%", NUL), a leading "/", and a (".", "..", "") "/" segment --
# and each row asserts ValueError from an arm or input spelling its kept leaf
# does not reach. All rows are kept per the issue's justify option: removing a
# leaf id would fail the collect-only gate (#1538), whose only waiver is the
# operator-applied collect-gate-exempt label.
TRAVERSAL_INPUTS = [
    # Bad-segment arm -- kept leaf covers leading "..".
    "../theme.py",  # kept leaf: ".." as the leading segment
    "fonts/../base.css",  # ".." in an interior position, after a valid prefix
    "./base.css",  # the "." segment alternative
    "a//b",  # the "" segment alternative, interior position
    "base.css/",  # the "" segment alternative, trailing position
    # Banned-char arm -- kept leaf covers the "%" char.
    "%2E%2E%2Fx",  # kept leaf: "%" ban, uppercase-hex spelling
    "%2e%2e/x",  # lowercase-hex spelling: pins rejection on the raw "%" char
    "C:",  # ":" ban, bare drive letter
    "C:/abs",  # ":" ban, drive-absolute spelling
    "C:../tokens.json",  # ":" ban, drive-relative ".." spelling
    "D:x",  # ":" ban, drive-relative file spelling
    "G:Downloads/x",  # ":" ban, drive-relative path spelling
    "..\\x",  # "\\" ban: ".." glued to "\\" is no "/" segment -- only the char ban fires
    "fonts\\..\\..",  # "\\" ban on backslash-separated ".." segments
    "\\\\server\\share\\x",  # "\\" ban on the UNC spelling
    "\x00",  # NUL ban, bare input
    "base.css\x00",  # NUL ban on the NUL-suffix truncation spelling
    # Rows the report did not flag: the two arms no kept leaf reaches.
    "",  # empty-path ban
    "/etc/passwd",  # leading-slash ban
    "//server/share/x",  # leading-slash ban on the "//"-prefixed spelling
]  # fmt: skip


@pytest.mark.parametrize("bad", TRAVERSAL_INPUTS)
def test_static_asset_rejects_traversal(bad: str) -> None:
    with pytest.raises(ValueError):
        static_asset(bad)


@pytest.mark.parametrize("rel", ASSETS)
def test_every_listed_asset_is_in_the_allowlist(rel: str) -> None:
    from charlie_work.dashboard.theme.assets import _asset_index

    assert rel in _asset_index()
    assert static_asset(rel).is_file()


def test_allowlist_excludes_non_static_siblings() -> None:
    from charlie_work.dashboard.theme.assets import _asset_index

    assert not any(k.endswith((".py", "tokens.json")) for k in _asset_index())


def test_static_asset_missing_is_file_not_found() -> None:
    with pytest.raises(FileNotFoundError):
        static_asset("nope.css")


def test_static_dir_is_a_directory() -> None:
    assert static_dir_traversable().is_dir()


def _defined(css: str) -> set[str]:
    return set(re.findall(r"(--[\w-]+)\s*:", css))


def test_base_css_uses_only_generated_custom_properties() -> None:
    generated = _defined(generate_css())
    used = set(re.findall(r"var\((--[\w-]+)", base_css()))
    assert used, "base.css should reference tokens"
    assert used <= generated, sorted(used - generated)
    # base.css must not mint its own properties; tokens.json is the single source.
    assert not _defined(base_css())


def test_reduced_motion_block_disables_animation_and_transition() -> None:
    css = base_css()
    m = re.search(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", css, re.S)
    assert m is not None
    body = m.group(1)
    assert "animation-iteration-count: 1 !important" in body
    assert "transition-duration: 0.001ms !important" in body
    assert "animation-duration: 0.001ms !important" in body


def test_focus_ring_and_phone_breakpoint_present() -> None:
    css = base_css()
    assert ":focus-visible { outline: 2px solid var(--lj-ink); outline-offset: 2px; }" in css
    assert "@media (max-width: 640px)" in css
    assert ".page > :not(header):not(.needs-me) { display: none; }" in css


def test_fonts_referenced_by_base_css_exist() -> None:
    for rel in re.findall(r'url\("/static/([^"]+)"\)', base_css()):
        assert static_asset(rel).is_file()


def test_stylesheet_is_tokens_then_base() -> None:
    css = stylesheet()
    assert css == generate_css() + "\n" + base_css()
    assert css.index(":root {") < css.index("@font-face")
