from __future__ import annotations

import ast
from pathlib import Path

import charlie_work
from _src_ast import parsed, source_files, source_text

PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent
EXCLUDED = frozenset(
    {"git_probes.py", "supervise.py", "ci_fleet_anchor.py", "janitor.py", "foreman/tree.py"}
)

_MARKERS = ("--is-ancestor", "--count", "ls-remote", "cat-file")
_PAIR_SHAPES = frozenset(
    {
        ("merge-base", "--is-ancestor"),
        ("rev-list", "--count"),
        ("cat-file", "-e"),
    }
)

# why: counts may only go down; lower the entry (delete it at zero) when a site moves onto git_probes; never raise one and never add a file.
PINNED: dict[str, int] = {
    "attempt_refs.py": 1,
    "worktree.py": 1,
}


def _string_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _remote_branch_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.startswith("refs/heads/")
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        return (
            isinstance(first, ast.Constant)
            and isinstance(first.value, str)
            and first.value.startswith("refs/heads/")
        )
    return False


def _elements_shape_lines(elements: list[ast.expr] | tuple[ast.expr, ...]) -> list[int]:
    lines: list[int] = []
    for index in range(len(elements) - 1):
        first = _string_constant(elements[index])
        second = _string_constant(elements[index + 1])
        if first is None or second is None:
            continue
        if (first, second) in _PAIR_SHAPES:
            lines.append(elements[index].lineno)
        elif (
            (first, second) == ("ls-remote", "origin")
            and index + 2 < len(elements)
            and _remote_branch_ref(elements[index + 2])
        ):
            lines.append(elements[index].lineno)
    return lines


def _shape_lines(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            lines.extend(_elements_shape_lines(node.elts))
        elif isinstance(node, ast.Call):
            lines.extend(_elements_shape_lines(node.args))
    return sorted(lines)


def _sites(root: Path) -> dict[str, list[int]]:
    sites: dict[str, list[int]] = {}
    for path in source_files(root):
        relative = path.relative_to(root).as_posix()
        if relative in EXCLUDED:
            continue
        text = source_text(path)
        if not any(marker in text for marker in _MARKERS):
            continue
        lines = _shape_lines(parsed(path))
        if lines:
            sites[relative] = lines
    return sites


def _violations(sites: dict[str, list[int]], pinned: dict[str, int]) -> list[str]:
    problems: list[str] = []
    for relative in sorted(sites):
        lines = sites[relative]
        allowed = pinned.get(relative, 0)
        if len(lines) > allowed:
            problems.append(
                f"{relative}: {len(lines)} inline git probe argv shape(s) at line(s) {lines}, "
                f"pinned at {allowed} -- ask git_probes instead of building this argv inline"
            )
    return problems


def test_scan_counts_each_probe_argv_shape() -> None:
    source = """
merge_probe = ["git", "merge-base", "--is-ancestor", a, b]
count_probe = ["git", "rev-list", "--count", f"{base}..{tip}"]
remote_probe = ["git", "ls-remote", "origin", "refs/heads/main"]
remote_probe_f = ["git", "ls-remote", "origin", f"refs/heads/{branch}"]
exists_probe = ["git", "cat-file", "-e", sha]
tuple_probe = ("git", "rev-list", "--count", rev)
_git(repo, "merge-base", "--is-ancestor", a, b)
"""

    assert _shape_lines(ast.parse(source)) == [2, 3, 4, 5, 6, 7, 8]


def test_scan_ignores_other_git_argv() -> None:
    source = '''
"""merge-base --is-ancestor rev-list --count ls-remote origin refs/heads/main cat-file -e"""
# merge-base --is-ancestor rev-list --count ls-remote origin refs/heads/main cat-file -e
salvage = ["git", "ls-remote", "origin", salvage_ref]
patterns = ["git", "ls-remote", "origin", *patterns]
merge_base = ["git", "merge-base", a, b]
rev_list = ["git", "rev-list", a]
cat_file = ["git", "cat-file", "-p", x]
'''

    assert _shape_lines(ast.parse(source)) == []


def test_scan_sees_the_pinned_sites() -> None:
    sites = _sites(PACKAGE_ROOT)

    assert sites, "the scan found no inline git probe argv shape at all"
    assert all((PACKAGE_ROOT / relative).is_file() for relative in EXCLUDED)
    assert all(relative not in sites for relative in EXCLUDED)


def test_inline_probe_argv_outside_git_probes_only_goes_down() -> None:
    problems = _violations(_sites(PACKAGE_ROOT), PINNED)

    assert not problems, "\n  ".join(["inline git probe argv ratchet:", *problems])


def test_ratchet_fails_on_a_new_inline_probe_outside_git_probes(tmp_path: Path) -> None:
    source = 'def probe(repo, a, b):\n    return ["git", "merge-base", "--is-ancestor", a, b]\n'
    (tmp_path / "new_module.py").write_text(source, encoding="utf-8")
    (tmp_path / "git_probes.py").write_text(source, encoding="utf-8")

    sites = _sites(tmp_path)

    assert sites == {"new_module.py": [2]}
    problems = _violations(sites, {})
    assert len(problems) == 1
    assert "new_module.py: 1 inline git probe argv shape(s) at line(s) [2]" in problems[0]
    assert "ask git_probes instead of building this argv inline" in problems[0]
    assert _violations({"new_module.py": [1, 2]}, {"new_module.py": 1})
    assert not _violations({"new_module.py": [2]}, {"new_module.py": 2})
    assert not _violations({"new_module.py": [2]}, {"new_module.py": 1})
