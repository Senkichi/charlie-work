from __future__ import annotations

import ast
import hashlib
import os
import pickle
from pathlib import Path

import pytest

REUSE_ENV = "CI_FLEET_TEST_REUSE"
REPO_ROOT = Path(__file__).resolve().parents[1]


def reuse_enabled() -> bool:
    return os.environ.get(REUSE_ENV, "").strip().lower() != "off"


def _digest(tree: ast.AST) -> str:
    return hashlib.sha256(pickle.dumps(tree, protocol=pickle.HIGHEST_PROTOCOL)).hexdigest()


def parsed_fresh(path: Path) -> ast.Module:
    return ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))


class SourceCache:
    def __init__(
        self, roots: tuple[Path, ...], *, text_roots: tuple[Path, ...] | None = None
    ) -> None:
        self._roots = tuple(Path(root).resolve() for root in roots)
        self._text_roots = tuple(
            Path(root).resolve() for root in (roots if text_roots is None else text_roots)
        )
        self._texts: dict[Path, str] = {}
        self._trees: dict[Path, tuple[ast.Module, str]] = {}
        self._files: dict[tuple[str, str], tuple[Path, ...]] = {}
        self._keys: dict[Path, Path | None] = {}
        self._text_keys: dict[Path, Path | None] = {}

    def _key(
        self, path: Path, roots: tuple[Path, ...], memo: dict[Path, Path | None]
    ) -> Path | None:
        if not reuse_enabled():
            return None
        try:
            return memo[path]
        except KeyError:
            pass
        try:
            resolved = Path(path).resolve()
        except OSError:
            resolved = None
        if resolved is not None and not any(resolved.is_relative_to(root) for root in roots):
            resolved = None
        memo[path] = resolved
        return resolved

    def source_text(self, path: Path) -> str:
        key = self._key(path, self._text_roots, self._text_keys)
        if key is None:
            return Path(path).read_text(encoding="utf-8")
        if key not in self._texts:
            self._texts[key] = key.read_text(encoding="utf-8")
        return self._texts[key]

    def parsed(self, path: Path) -> ast.Module:
        key = self._key(path, self._roots, self._keys)
        if key is None:
            return parsed_fresh(path)
        if key not in self._trees:
            tree = ast.parse(self.source_text(key), filename=str(key))
            self._trees[key] = (tree, _digest(tree))
        return self._trees[key][0]

    def parsed_source(self, source: str, filename: str = "<unknown>") -> ast.Module:
        key = (
            None if filename == "<unknown>" else self._key(Path(filename), self._roots, self._keys)
        )
        if key is not None and key.is_file() and source == self.source_text(key):
            return self.parsed(key)
        return ast.parse(source, filename=filename)

    def source_files(self, root: Path, pattern: str = "*.py") -> tuple[Path, ...]:
        cacheable = self._key(root, self._text_roots, self._text_keys) is not None
        key = (str(root), pattern)
        if cacheable and key in self._files:
            return self._files[key]
        files = tuple(sorted(Path(root).rglob(pattern)))
        if cacheable:
            self._files[key] = files
        return files

    def mutated_paths(self) -> list[Path]:
        return [path for path, (tree, digest) in self._trees.items() if _digest(tree) != digest]


_CACHE = SourceCache(
    (REPO_ROOT / "src", REPO_ROOT / "scripts"),
    text_roots=(REPO_ROOT,),
)


def source_text(path: Path) -> str:
    return _CACHE.source_text(path)


def parsed(path: Path) -> ast.Module:
    return _CACHE.parsed(path)


def parsed_source(source: str, filename: str = "<unknown>") -> ast.Module:
    return _CACHE.parsed_source(source, filename)


def source_files(root: Path, pattern: str = "*.py") -> tuple[Path, ...]:
    return _CACHE.source_files(root, pattern)


def assert_no_mutations(cache: SourceCache | None = None) -> None:
    mutated = (cache or _CACHE).mutated_paths()
    if mutated:
        pytest.fail(
            "shared AST mutated by a test (use _src_ast.parsed_fresh for a private copy): "
            + ", ".join(str(path) for path in mutated),
            pytrace=False,
        )
