from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

_INSTALLED_MARKER = "__delegate_installed_names__"

DELEGATE_ADAPTER_ATTR = "__delegate_adapter__"

_ADAPTER_PROPERTY = "property"
_ADAPTER_STATICMETHOD = "staticmethod"


def as_property(fn: Callable[..., Any]) -> Callable[..., Any]:
    setattr(fn, DELEGATE_ADAPTER_ATTR, _ADAPTER_PROPERTY)
    return fn


def as_staticmethod(fn: Callable[..., Any]) -> Callable[..., Any]:
    setattr(fn, DELEGATE_ADAPTER_ATTR, _ADAPTER_STATICMETHOD)
    return fn


def _routable_defs(module: ModuleType) -> Iterator[tuple[str, Callable[..., Any]]]:
    for name, obj in vars(module).items():
        if name.startswith("__") and name.endswith("__"):
            continue
        if isinstance(obj, (property, staticmethod, classmethod)):
            raise TypeError(
                f"{module.__name__}.{name} is a bare "
                f"{type(obj).__name__} object; a routed member must be a plain "
                f"function (def), not a decorator-applied object -- the builtin "
                f"decorator is not introspectable as a routable def and would be "
                f"silently dropped"
            )
        if not inspect.isfunction(obj):
            continue
        if obj.__module__ != module.__name__:
            continue
        yield name, obj


def _build_routes(modules: tuple[ModuleType, ...]) -> dict[str, ModuleType]:
    routes: dict[str, ModuleType] = {}
    for module in modules:
        for name, _fn in _routable_defs(module):
            existing = routes.get(name)
            if existing is not None:
                raise ValueError(
                    f"delegate routing collision: {name!r} is declared by both "
                    f"{existing.__name__!r} and {module.__name__!r}; each routed "
                    f"member must belong to exactly one destination module "
                    f"(last-writer-wins would silently drop one route otherwise)"
                )
            routes[name] = module
    return routes


def _reserved_init_attrs(owner_cls: type) -> frozenset[str]:
    init = owner_cls.__init__
    if init is object.__init__:
        return frozenset()
    try:
        source = textwrap.dedent(inspect.getsource(init))
    except (OSError, TypeError):
        return frozenset()
    func = next(
        (
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "__init__"
        ),
        None,
    )
    if func is None:
        return frozenset()
    self_name = func.args.args[0].arg if func.args.args else "self"
    reserved: set[str] = set()

    def _collect(target: ast.expr) -> None:
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == self_name
        ):
            reserved.add(target.attr)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                _collect(elt)
        elif isinstance(target, ast.Starred):
            _collect(target.value)

    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect(tgt)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            _collect(node.target)
    return frozenset(reserved)


def _adapt(fn: Callable[..., Any]) -> Any:
    adapter = getattr(fn, DELEGATE_ADAPTER_ATTR, None)
    if adapter == _ADAPTER_PROPERTY:
        return property(fn)
    if adapter == _ADAPTER_STATICMETHOD:
        return staticmethod(fn)
    return fn


def _install_delegates(owner_cls: type, modules: tuple[ModuleType, ...]) -> None:
    routes = _build_routes(modules)
    reserved = _reserved_init_attrs(owner_cls) if routes else frozenset()
    installed: set[str] = set(owner_cls.__dict__.get(_INSTALLED_MARKER, frozenset()))
    for name, module in routes.items():
        if name in installed:
            continue
        if name in reserved:
            raise ValueError(
                f"delegate {name!r} (from {module.__name__!r}) collides with the "
                f"instance attribute 'self.{name}' assigned in "
                f"{owner_cls.__name__}.__init__; a class-level function of that "
                f"name installs but is permanently masked by the instance "
                f"attribute at runtime -- rename the moved member or the attribute"
            )
        if name in owner_cls.__dict__:
            raise ValueError(
                f"delegate {name!r} (from {module.__name__!r}) would shadow an "
                f"existing member already defined on {owner_cls.__name__}; a leaf "
                f"that moves a body must remove the lexical def from the class in "
                f"the same PR before the installer can attach the delegate"
            )
        setattr(owner_cls, name, _adapt(getattr(module, name)))
        installed.add(name)
    setattr(owner_cls, _INSTALLED_MARKER, frozenset(installed))


def _declared_top_level_defs(module: ModuleType) -> frozenset[str]:
    path = getattr(module, "__file__", None)
    if path is None:
        return frozenset()
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return frozenset()
    return frozenset(
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not (node.name.startswith("__") and node.name.endswith("__"))
    )


def _assert_fully_initialized(module: ModuleType) -> None:
    routable = {name for name, _fn in _routable_defs(module)}
    missing = sorted(_declared_top_level_defs(module) - routable)
    if not missing:
        return
    preview = ", ".join(missing[:10])
    if len(missing) > 10:
        preview += f", ... (+{len(missing) - 10} more)"
    raise ImportError(
        f"{module.__name__} is only partially initialized: {len(missing)} "
        f"top-level def(s) declared in its source are not routable members "
        f"({preview}). This is the partial-module import-order hazard: the "
        f"submodule was imported while charlie_work.workflow was mid-import, "
        f"so its own 'import charlie_work.workflow as _wf' line suspended "
        f"execution and delegate discovery can only see the names bound "
        f"above that line. Import charlie_work.workflow before importing "
        f"charlie_work.orchestration.* submodules directly (or a top-level "
        f"def was rebound to a non-function after definition)."
    )


def discover_delegate_modules(package: ModuleType) -> tuple[ModuleType, ...]:
    modules: list[ModuleType] = []
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda i: i.name):
        if info.ispkg:
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        _assert_fully_initialized(module)
        modules.append(module)
    return tuple(modules)
