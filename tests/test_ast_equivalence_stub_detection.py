from __future__ import annotations

import textwrap

from charlie_work.ast_equivalence_gate import (
    derive_moved_symbols,
    extract_symbols,
)
from charlie_work.ast_equivalence_stub_detection import _is_trivial_stub_dump


def test_derive_moved_prefers_concrete_impl_over_protocol_stub() -> None:
    base_source = textwrap.dedent("""
        class GitHub:
            def foo(self):
                return 42
    """)
    head_old_source = textwrap.dedent("""
        class GitHub:
            pass
    """)
    head_new_source = textwrap.dedent("""
        from typing import Protocol

        class FooLike(Protocol):
            def foo(self) -> int: ...

        class Foo:
            def foo(self):
                return 42
    """)
    base = {"src/github.py": extract_symbols(base_source, "github.py")}
    head = {
        "src/github.py": extract_symbols(head_old_source, "github.py"),
        "src/foo.py": extract_symbols(head_new_source, "foo.py"),
    }
    moved = derive_moved_symbols(base, head)
    foo_moves = [m for m in moved if m.name == "foo"]
    assert len(foo_moves) == 1
    assert foo_moves[0].dest_class == "Foo"
    assert foo_moves[0].dest_file == "src/foo.py"
    assert foo_moves[0].equivalent is True


def test_derive_moved_falls_back_to_stub_when_only_candidate() -> None:
    base_source = textwrap.dedent("""
        class GitHub:
            def foo(self):
                return 42
    """)
    head_old_source = textwrap.dedent("""
        class GitHub:
            pass
    """)
    head_new_source = textwrap.dedent("""
        from typing import Protocol

        class FooLike(Protocol):
            def foo(self) -> int: ...
    """)
    base = {"src/github.py": extract_symbols(base_source, "github.py")}
    head = {
        "src/github.py": extract_symbols(head_old_source, "github.py"),
        "src/foo.py": extract_symbols(head_new_source, "foo.py"),
    }
    moved = derive_moved_symbols(base, head)
    foo_moves = [m for m in moved if m.name == "foo"]
    assert len(foo_moves) == 1
    assert foo_moves[0].dest_class == "FooLike"
    assert foo_moves[0].equivalent is False


def test_is_trivial_stub_dump_detects_each_stub_shape() -> None:
    assert _is_trivial_stub_dump(
        extract_symbols("class C:\n    def m(self): ...\n", "t.py")["C.m"]
    )
    assert _is_trivial_stub_dump(
        extract_symbols("class C:\n    def m(self):\n        pass\n", "t.py")["C.m"]
    )
    assert _is_trivial_stub_dump(
        extract_symbols('class C:\n    def m(self):\n        """stub"""\n', "t.py")["C.m"]
    )
    assert not _is_trivial_stub_dump(
        extract_symbols("class C:\n    def m(self):\n        return 42\n", "t.py")["C.m"]
    )
    nested = (
        "class C:\n    def m(self):\n        def inner():\n            pass\n        return 42\n"
    )
    assert not _is_trivial_stub_dump(extract_symbols(nested, "t.py")["C.m"])
    multi = 'class C:\n    def m(self):\n        """doc"""\n        return 42\n'
    assert not _is_trivial_stub_dump(extract_symbols(multi, "t.py")["C.m"])


def test_is_trivial_stub_dump_string_literal_brackets_do_not_desync() -> None:
    stub_marker = 'class C:\n    def m(self, x="body=["):\n        pass\n'
    assert _is_trivial_stub_dump(extract_symbols(stub_marker, "t.py")["C.m"]), (
        "pass-only stub with default arg 'body=[' must still be detected as a stub"
    )

    stub_unmatched = 'class C:\n    def m(self, x="has ] inside"):\n        pass\n'
    assert _is_trivial_stub_dump(extract_symbols(stub_unmatched, "t.py")["C.m"]), (
        "pass-only stub with default arg containing ']' must still be detected"
    )

    stub_ellipsis = 'class C:\n    def m(self, x="open [ bracket"):\n        ...\n'
    assert _is_trivial_stub_dump(extract_symbols(stub_ellipsis, "t.py")["C.m"]), (
        "... stub with default arg containing '[' must still be detected"
    )

    impl = 'class C:\n    def m(self):\n        """doc with ] bracket"""\n        return 42\n'
    assert not _is_trivial_stub_dump(extract_symbols(impl, "t.py")["C.m"]), (
        "docstring-with-bracket + return must not be misclassified as a stub"
    )

    impl_marker = 'class C:\n    def m(self):\n        """see body=[ ..."""\n        return 42\n'
    assert not _is_trivial_stub_dump(extract_symbols(impl_marker, "t.py")["C.m"]), (
        "docstring containing 'body=[' + return must not be misclassified as a stub"
    )


def test_derive_moved_prefers_non_stub_with_bracket_in_default_arg() -> None:
    base_source = textwrap.dedent("""
        class GitHub:
            def foo(self):
                return 42
    """)
    head_old_source = textwrap.dedent("""
        class GitHub:
            pass
    """)
    head_new_source = textwrap.dedent("""
        from typing import Protocol

        class FooLike(Protocol):
            def foo(self, x="body=[") -> int: ...

        class Foo:
            def foo(self):
                return 42
    """)
    base = {"src/github.py": extract_symbols(base_source, "github.py")}
    head = {
        "src/github.py": extract_symbols(head_old_source, "github.py"),
        "src/foo.py": extract_symbols(head_new_source, "foo.py"),
    }
    moved = derive_moved_symbols(base, head)
    foo_moves = [m for m in moved if m.name == "foo"]
    assert len(foo_moves) == 1
    assert foo_moves[0].dest_class == "Foo"
    assert foo_moves[0].equivalent is True
