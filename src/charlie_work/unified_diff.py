from __future__ import annotations

from collections.abc import Iterator


def iter_diff_files(diff: str) -> Iterator[tuple[str, bool, list[str]]]:
    sections = diff.split("\ndiff --git")
    for section in sections:
        if not section.strip():
            continue
        if not section.startswith("diff --git"):
            section = "diff --git" + section

        current_file: str | None = None
        current_hunks: list[str] = []
        is_new_file = False

        for line in section.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:]
            elif line.startswith("new file mode"):
                is_new_file = True
            elif line.startswith("@@"):
                current_hunks.append(line)
            elif current_hunks:
                if not line.startswith("\\"):
                    current_hunks.append(line)

        if current_file is not None:
            yield current_file, is_new_file, current_hunks
