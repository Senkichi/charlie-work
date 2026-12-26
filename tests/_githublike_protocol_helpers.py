from __future__ import annotations

import ast
import inspect
from pathlib import Path

import charlie_work.github as _github_module
from _src_ast import parsed


def _compatible_signature(proto_sig: inspect.Signature, concrete_sig: inspect.Signature) -> None:
    proto_params = [p for n, p in proto_sig.parameters.items() if n != "self"]
    concrete_params = [p for n, p in concrete_sig.parameters.items() if n != "self"]
    assert len(proto_params) == len(concrete_params), (
        f"parameter count differs: {proto_sig} vs {concrete_sig}"
    )
    for proto_param, concrete_param in zip(proto_params, concrete_params):
        assert proto_param.name == concrete_param.name, (
            f"parameter name differs for {proto_sig}: "
            f"{proto_param.name!r} vs {concrete_param.name!r}"
        )
        assert proto_param.kind == concrete_param.kind, (
            f"parameter kind differs for {proto_param.name}: "
            f"{proto_param.kind} vs {concrete_param.kind}"
        )
    if proto_sig.return_annotation is not inspect.Signature.empty:
        assert concrete_sig.return_annotation is not inspect.Signature.empty, (
            f"concrete missing return annotation for {proto_sig}"
        )
        assert proto_sig.return_annotation == concrete_sig.return_annotation, (
            f"return annotation differs: {proto_sig.return_annotation} "
            f"vs {concrete_sig.return_annotation}"
        )


def _lexical_github_defs() -> set[str]:
    tree = parsed(Path(_github_module.__file__))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "GitHub":
            return {
                child.name
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not (child.name.startswith("__") and child.name.endswith("__"))
            }
    raise AssertionError("GitHub class definition not found in charlie_work/github.py source")
