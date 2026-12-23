from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class MojibakeFinding:
    path: str
    line_number: int
    content: str
    recovered: str


def _try_recover(text: str) -> str | None:
    try:
        recovered = text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None
    if recovered != text:
        return recovered
    return None


def _cp1252_chunks(text: str) -> Iterator[str]:
    current: list[str] = []
    for ch in text:
        try:
            ch.encode("cp1252")
        except UnicodeEncodeError:
            if current:
                yield "".join(current)
                current = []
            continue
        current.append(ch)
    if current:
        yield "".join(current)


def is_mojibake(text: str) -> bool:
    if _try_recover(text) is not None:
        return True
    return any(_try_recover(chunk) is not None for chunk in _cp1252_chunks(text))


def recover_mojibake(text: str) -> str | None:
    recovered = _try_recover(text)
    if recovered is not None:
        return recovered
    for chunk in _cp1252_chunks(text):
        recovered = _try_recover(chunk)
        if recovered is not None:
            return recovered
    return None


def find_mojibake_in_diff(diff_text: str) -> list[MojibakeFinding]:
    findings: list[MojibakeFinding] = []
    current_path = ""
    new_line_number = 0

    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            rest = line[4:]
            if rest == "/dev/null":
                current_path = ""
            elif rest.startswith("b/"):
                current_path = rest[2:]
            else:
                current_path = rest
            continue

        if line.startswith("@@"):
            new_line_number = _parse_new_start(line)
            continue

        if not line.startswith("+"):
            if line.startswith(" ") and not line.startswith("-"):
                new_line_number += 1
            elif line.startswith("-") and not line.startswith("---"):
                pass
            continue

        if not current_path:
            continue

        content = line[1:]
        line_no = new_line_number
        new_line_number += 1

        recovered = recover_mojibake(content)
        if recovered is not None:
            findings.append(
                MojibakeFinding(
                    path=current_path,
                    line_number=line_no,
                    content=content,
                    recovered=recovered,
                )
            )

    return findings


def _parse_new_start(hunk_header: str) -> int:
    plus_idx = hunk_header.find("+", 3)
    if plus_idx == -1:
        return 0
    rest = hunk_header[plus_idx + 1 :]
    num_str = ""
    for ch in rest:
        if ch.isdigit():
            num_str += ch
        else:
            break
    return int(num_str) if num_str else 0
