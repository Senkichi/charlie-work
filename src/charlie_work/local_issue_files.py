from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .atomic_write import write_bytes_atomic

ISSUE_FILENAME_RE = re.compile(r"^(\d+)_.+\.md$")

_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*(?P<nl>\r?\n)(?P<fm>.*?)(?:\r?\n)---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)

COMMENTS_MARKER = "<!-- charlie-work:comments -->"
_COMMENT_SEPARATOR = "<!-- charlie-work:comment -->"

STATE_OPEN = "OPEN"
STATE_CLOSED = "CLOSED"


@dataclass(frozen=True)
class LocalIssue:
    number: int
    path: Path
    title: str
    state: str
    labels: tuple[str, ...]
    body: str
    comments: tuple[str, ...]
    created_at: str
    updated_at: str
    author: str
    resolved: str

    @property
    def is_open(self) -> bool:
        return self.state == STATE_OPEN

    def to_github_dict(self, *, url: str) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "url": url,
            "body": self.body,
            "labels": [{"name": name} for name in self.labels],
            "assignees": [],
            "author": {"login": self.author},
            "comments": [{"body": text} for text in self.comments],
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "state": self.state,
        }


@dataclass(frozen=True)
class IssueFileProblem:
    path: Path
    reason: str


@dataclass(frozen=True)
class IssueScan:
    issues: tuple[LocalIssue, ...]
    problems: tuple[IssueFileProblem, ...]

    def by_number(self) -> dict[int, LocalIssue]:
        return {issue.number: issue for issue in self.issues}


class IssueFileError(ValueError): ...


def issue_number_from_name(name: str) -> int | None:
    match = ISSUE_FILENAME_RE.match(name)
    return int(match.group(1)) if match else None


def _iso_timestamp(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value)
    return text if "T" in text else f"{text}T00:00:00Z"


def _normalize_labels(value: Any, path: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise IssueFileError(f"{path.name}: 'labels' must be a list of strings")
    return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))


def parse_issue_text(text: str, path: Path, *, updated_at: str = "") -> LocalIssue:
    number = issue_number_from_name(path.name)
    if number is None:
        raise IssueFileError(f"{path.name}: filename does not start with an issue number")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise IssueFileError(f"{path.name}: no '---' fenced frontmatter block")
    try:
        meta = yaml.safe_load(match.group("fm")) or {}
    except yaml.YAMLError as exc:
        raise IssueFileError(f"{path.name}: frontmatter is not valid YAML ({exc})") from exc
    if not isinstance(meta, dict):
        raise IssueFileError(f"{path.name}: frontmatter must be a YAML mapping")

    raw_state = str(meta.get("state") or "open").strip().lower()
    if raw_state not in ("open", "closed"):
        raise IssueFileError(f"{path.name}: 'state' must be open or closed, got {raw_state!r}")

    remainder = text[match.end() :]
    body, _, comment_block = remainder.partition(COMMENTS_MARKER)
    comments = tuple(
        chunk.strip() for chunk in comment_block.split(_COMMENT_SEPARATOR) if chunk.strip()
    )
    return LocalIssue(
        number=number,
        path=path,
        title=str(meta.get("title") or path.stem),
        state=STATE_OPEN if raw_state == "open" else STATE_CLOSED,
        labels=_normalize_labels(meta.get("labels"), path),
        body=body.strip(),
        comments=comments,
        created_at=_iso_timestamp(meta.get("created")),
        updated_at=updated_at,
        author=str(meta.get("author") or ""),
        resolved=str(meta.get("resolved") or ""),
    )


def read_issue(path: Path) -> LocalIssue:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IssueFileError(f"{path.name}: not valid UTF-8 ({exc})") from exc
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    return parse_issue_text(text, path, updated_at=mtime.strftime("%Y-%m-%dT%H:%M:%SZ"))


def scan_issues(issues_dir: Path) -> IssueScan:
    if not issues_dir.is_dir():
        return IssueScan((), (IssueFileProblem(issues_dir, "issues directory does not exist"),))

    loaded: list[LocalIssue] = []
    problems: list[IssueFileProblem] = []
    for path in sorted(issues_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file() or issue_number_from_name(path.name) is None:
            continue
        try:
            loaded.append(read_issue(path))
        except (IssueFileError, OSError) as exc:
            problems.append(IssueFileProblem(path, str(exc)))

    paths_by_number: dict[int, list[Path]] = {}
    for issue in loaded:
        paths_by_number.setdefault(issue.number, []).append(issue.path)
    duplicated = {number for number, paths in paths_by_number.items() if len(paths) > 1}
    for number in sorted(duplicated):
        names = ", ".join(p.name for p in paths_by_number[number])
        problems.extend(
            IssueFileProblem(p, f"issue number {number} is claimed by multiple files: {names}")
            for p in paths_by_number[number]
        )
    issues = tuple(issue for issue in loaded if issue.number not in duplicated)
    return IssueScan(issues, tuple(problems))


def render_flow_list(values: tuple[str, ...]) -> str:
    return yaml.safe_dump(list(values), default_flow_style=True, width=2**31).strip()


_KEY_LINE_RE_TEMPLATE = r"^{key}[ \t]*:"
_CONTINUATION_RE = re.compile(r"^(?:[ \t]+\S|-[ \t]|-$|[ \t]*$)")


def rewrite_frontmatter_key(text: str, key: str, rendered_value: str) -> str:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise IssueFileError("no '---' fenced frontmatter block")
    newline = match.group("nl")
    lines = match.group("fm").split(newline)
    key_re = re.compile(_KEY_LINE_RE_TEMPLATE.format(key=re.escape(key)))
    new_line = f"{key}: {rendered_value}"

    start = next((i for i, line in enumerate(lines) if key_re.match(line)), None)
    if start is None:
        rewritten = [*lines, new_line]
    else:
        end = start + 1
        while end < len(lines) and _CONTINUATION_RE.match(lines[end]):
            end += 1
        while end > start + 1 and lines[end - 1].strip() == "":
            end -= 1
        rewritten = [*lines[:start], new_line, *lines[end:]]

    fm_start, fm_end = match.span("fm")
    return text[:fm_start] + newline.join(rewritten) + text[fm_end:]


def append_comment(text: str, comment: str, *, timestamp: str) -> str:
    match = _FRONTMATTER_RE.match(text)
    newline = match.group("nl") if match else "\n"
    entry = newline.join((f"**charlie-work** ({timestamp})", "", *comment.strip().splitlines()))
    base = text.rstrip("\r\n")
    if COMMENTS_MARKER not in text:
        base = newline.join((base, "", COMMENTS_MARKER))
    return newline.join((base, "", _COMMENT_SEPARATOR, entry, ""))


def write_text_atomic(path: Path, text: str) -> None:
    write_bytes_atomic(path, text.encode("utf-8"))


_SLUG_RUN_RE = re.compile(r"[^a-z0-9]+")
_SLUG_MAX = 60


def new_issue_filename(number: int, title: str) -> str:
    slug = _SLUG_RUN_RE.sub("-", title.lower()).strip("-")[:_SLUG_MAX].rstrip("-")
    return f"{number:03d}_{slug or 'issue'}.md"


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _check_body_markup(body: str) -> str:
    for marker in (COMMENTS_MARKER, _COMMENT_SEPARATOR):
        if marker in body:
            raise IssueFileError(f"issue body must not contain reserved markup {marker!r}")
    return body


_RENDER_SELFCHECK_PATH = Path("000_render_selfcheck.md")


def render_issue_text(*, title: str, body: str, labels: tuple[str, ...], created: str) -> str:
    normalized = _lf(_check_body_markup(body)).strip()
    lines = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        "state: open",
        f"labels: {render_flow_list(labels)}",
        f'created: "{created}"',
        "---",
    ]
    text = "\n".join(lines) + "\n" + normalized + "\n"
    try:
        parsed = parse_issue_text(text, _RENDER_SELFCHECK_PATH)
    except IssueFileError as exc:
        raise IssueFileError(f"title/body are not storable in an issue file: {exc}") from exc
    if parsed.title != title or parsed.body != normalized:
        raise IssueFileError(
            "title/body are not storable in an issue file: rendered text parses "
            f"back to title={parsed.title!r} body={parsed.body!r}"
        )
    return text


def rewrite_body(text: str, body: str) -> str:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise IssueFileError("no '---' fenced frontmatter block")
    newline = match.group("nl")
    normalized = _lf(_check_body_markup(body)).strip("\r\n").replace("\n", newline)
    head = text[: match.end()]
    if not head.endswith("\n"):
        head += newline
    tail = text[match.end() :]
    marker_at = tail.find(COMMENTS_MARKER)
    if marker_at < 0:
        return head + normalized + newline
    return head + newline.join((normalized, "", tail[marker_at:]))
