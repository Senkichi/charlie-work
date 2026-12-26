from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from _src_ast import parsed

import charlie_work.orchestration as _orchestration
import charlie_work.workflow_delegation as wd
from charlie_work.attachment_contracts.archetypes import scan_source
from charlie_work.ratchet_baseline import BaselineFormatError, load_set_baseline
from charlie_work.workflow import OrchestratorApp

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW_PY = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"

_PRE_CAMPAIGN_MEMBER_SURFACE = 132

_POST_CAMPAIGN_SURFACE_ADDITIONS_DIR = (
    Path(__file__).parent / "baselines" / "post_campaign_surface_additions"
)

_POST_CAMPAIGN_LEXICAL_ADDITIONS_DIR = (
    Path(__file__).parent / "baselines" / "post_campaign_lexical_additions"
)


def _post_campaign_lexical_additions() -> frozenset[str]:
    try:
        return load_set_baseline(_POST_CAMPAIGN_LEXICAL_ADDITIONS_DIR)
    except BaselineFormatError as exc:
        pytest.fail(
            f"post-campaign lexical-additions baseline is missing or malformed "
            f"at {_POST_CAMPAIGN_LEXICAL_ADDITIONS_DIR} (fail closed): {exc}"
        )


def _post_campaign_surface_additions() -> frozenset[str]:
    try:
        return load_set_baseline(_POST_CAMPAIGN_SURFACE_ADDITIONS_DIR)
    except BaselineFormatError as exc:
        pytest.fail(
            f"post-campaign surface-additions baseline is missing or malformed "
            f"at {_POST_CAMPAIGN_SURFACE_ADDITIONS_DIR} (fail closed): {exc}"
        )


def _apc_orchestratorapp_member_count() -> int:
    points = scan_source(_WORKFLOW_PY.read_text(encoding="utf-8"), "src/charlie_work/workflow.py")
    return next(
        p.member_count for p in points if p.kind == "class" and p.identity == "OrchestratorApp"
    )


def _installed_delegate_names() -> frozenset[str]:
    return frozenset(vars(OrchestratorApp).get(wd._INSTALLED_MARKER, frozenset()))


def _make_module(name: str, **defs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for attr, value in defs.items():
        if callable(value) and hasattr(value, "__module__"):
            try:
                value.__module__ = name
            except (AttributeError, TypeError):
                pass
        setattr(module, attr, value)
    return module


def test_routable_defs_positive_control_excludes_dunder_and_imported() -> None:
    def _private(self) -> str:  # noqa: ARG001
        return "private"

    def public(self) -> str:  # noqa: ARG001
        return "public"

    def __dunderish__(self) -> str:  # noqa: ARG001, N807
        return "dunder"

    def imported(self) -> str:  # noqa: ARG001
        return "imported"

    module = _make_module(
        "synthetic_routable",
        _private=_private,
        public=public,
        __dunderish__=__dunderish__,
    )
    imported.__module__ = "some.other.module"
    module.imported = imported

    names = {name for name, _fn in wd._routable_defs(module)}
    assert names == {"_private", "public"}


def test_routable_defs_bare_property_object_raises() -> None:
    def layout(self) -> str:  # noqa: ARG001
        return "L"

    module = _make_module("synthetic_bad_property")
    module.layout = property(layout)

    with pytest.raises(TypeError) as exc_info:
        list(wd._routable_defs(module))
    assert "property" in str(exc_info.value)
    assert "plain function" in str(exc_info.value)


def test_routable_defs_bare_staticmethod_object_raises() -> None:
    def helper() -> str:
        return "S"

    module = _make_module("synthetic_bad_static")
    module.helper = staticmethod(helper)

    with pytest.raises(TypeError) as exc_info:
        list(wd._routable_defs(module))
    assert "staticmethod" in str(exc_info.value)
    assert "plain function" in str(exc_info.value)


def test_build_routes_maps_name_to_module() -> None:
    def foo(self) -> None:  # noqa: ARG001
        ...

    def bar(self) -> None:  # noqa: ARG001
        ...

    mod_a = _make_module("synthetic_a", foo=foo)
    mod_b = _make_module("synthetic_b", bar=bar)

    routes = wd._build_routes((mod_a, mod_b))
    assert routes == {"foo": mod_a, "bar": mod_b}


def test_build_routes_collision_raises() -> None:
    def dup(self) -> None:  # noqa: ARG001
        ...

    def dup2(self) -> None:  # noqa: ARG001
        ...

    mod_a = _make_module("synthetic_c", dup=dup)
    mod_b = _make_module("synthetic_d", dup=dup2)

    with pytest.raises(ValueError) as exc_info:
        wd._build_routes((mod_a, mod_b))
    assert "dup" in str(exc_info.value)


def test_build_routes_positive_control_disjoint() -> None:
    def alpha(self) -> None:  # noqa: ARG001
        ...

    def beta(self) -> None:  # noqa: ARG001
        ...

    mod_a = _make_module("synthetic_e", alpha=alpha)
    mod_b = _make_module("synthetic_f", beta=beta)

    routes = wd._build_routes((mod_a, mod_b))
    assert set(routes) == {"alpha", "beta"}


def test_install_delegates_shadow_existing_def_raises() -> None:
    def existing(self) -> str:  # noqa: ARG001
        return "module-body"

    module = _make_module("synthetic_shadow", existing=existing)

    class _Owner:
        def existing(self) -> str:
            return "class-body"

    with pytest.raises(ValueError) as exc_info:
        wd._install_delegates(_Owner, (module,))
    assert "existing" in str(exc_info.value)
    assert _Owner().existing() == "class-body"


def test_installed_function_binds_as_method_and_receives_instance() -> None:
    def whoami(self) -> object:  # noqa: ARG001
        return self

    module = _make_module("synthetic_bind", whoami=whoami)

    class _Owner:
        pass

    wd._install_delegates(_Owner, (module,))
    inst = _Owner()
    assert inst.whoami() is inst


def test_install_delegates_is_idempotent() -> None:
    def again(self) -> str:  # noqa: ARG001
        return "ok"

    module = _make_module("synthetic_idem", again=again)

    class _Owner:
        pass

    wd._install_delegates(_Owner, (module,))
    wd._install_delegates(_Owner, (module,))
    assert _Owner().again() == "ok"


def test_install_delegates_empty_routes_is_noop() -> None:
    class _Owner:
        pass

    wd._install_delegates(_Owner, ())
    assert frozenset(vars(_Owner).get(wd._INSTALLED_MARKER, frozenset())) == frozenset()
    assert not [name for name in vars(_Owner) if not name.startswith("__")]


def test_reinstall_during_active_patch_preserves_patch() -> None:
    def act(self) -> str:  # noqa: ARG001
        return "real"

    module = _make_module("synthetic_reinstall_patch", act=act)

    class _Owner:
        pass

    wd._install_delegates(_Owner, (module,))
    with mock.patch.object(_Owner, "act", return_value="patched"):
        assert _Owner().act() == "patched"
        wd._install_delegates(_Owner, (module,))
        assert _Owner().act() == "patched"
    assert _Owner().act() == "real"


def test_install_delegates_reserved_instance_attr_raises() -> None:
    def status(self) -> str:  # noqa: ARG001
        return "delegated"

    def other(self) -> str:  # noqa: ARG001
        return "delegated"

    class _Owner:
        def __init__(self) -> None:
            self.status = "instance-data"

    colliding = _make_module("synthetic_reserved", status=status)
    with pytest.raises(ValueError) as exc_info:
        wd._install_delegates(_Owner, (colliding,))
    assert "status" in str(exc_info.value)

    ok = _make_module("synthetic_reserved_ok", other=other)
    wd._install_delegates(_Owner, (ok,))
    assert _Owner().other() == "delegated"


def test_install_delegates_object_init_owner_installs() -> None:
    def act(self) -> str:  # noqa: ARG001
        return "ok"

    module = _make_module("synthetic_object_init", act=act)

    class _Owner:
        pass

    wd._install_delegates(_Owner, (module,))
    assert _Owner().act() == "ok"


def _owner_with_delegate(mod_name: str, fn_name: str, body: object) -> type:
    module = _make_module(mod_name, **{fn_name: body})

    class _Owner:
        pass

    wd._install_delegates(_Owner, (module,))
    return _Owner


def test_tier_a_class_patch_intercepts() -> None:
    def act(self) -> str:  # noqa: ARG001
        return "real"

    owner = _owner_with_delegate("synthetic_tier_a", "act", act)
    inst = owner()
    with mock.patch.object(owner, "act", return_value="patched"):
        assert inst.act() == "patched"
    assert inst.act() == "real"


def test_tier_b_instance_patch_object_intercepts() -> None:
    def act(self) -> str:  # noqa: ARG001
        return "real"

    owner = _owner_with_delegate("synthetic_tier_b1", "act", act)
    inst = owner()
    with mock.patch.object(inst, "act", return_value="patched"):
        assert inst.act() == "patched"
    assert inst.act() == "real"


def test_tier_b_monkeypatch_setattr_intercepts(monkeypatch: pytest.MonkeyPatch) -> None:
    def act(self) -> str:  # noqa: ARG001
        return "real"

    owner = _owner_with_delegate("synthetic_tier_b2", "act", act)
    inst = owner()
    monkeypatch.setattr(inst, "act", lambda: "patched")
    assert inst.act() == "patched"
    monkeypatch.undo()
    assert inst.act() == "real"


def test_subclass_override_intercepts() -> None:
    def act(self) -> str:  # noqa: ARG001
        return "base"

    base = _owner_with_delegate("synthetic_subclass", "act", act)

    class _Sub(base):  # type: ignore[valid-type, misc]
        def act(self) -> str:
            return "sub"

    assert _Sub().act() == "sub"
    assert base().act() == "base"


def test_adapter_markers_present_and_wrap_at_l09() -> None:
    for present in ("as_property", "as_staticmethod", "_adapt", "DELEGATE_ADAPTER_ATTR"):
        assert hasattr(wd, present), (
            f"{present!r} is absent from workflow_delegation; the adapter surface "
            f"is reintroduced at L09 (design Section 3.3) with its first consumer"
        )

    def _prop_fn(self) -> str:  # noqa: ARG001
        return "P"

    def _static_fn(x: int) -> int:
        return x

    def _plain_fn(self) -> str:  # noqa: ARG001
        return "plain"

    assert wd.as_property(_prop_fn) is _prop_fn
    assert getattr(_prop_fn, wd.DELEGATE_ADAPTER_ATTR) == wd._ADAPTER_PROPERTY
    assert wd.as_staticmethod(_static_fn) is _static_fn
    assert getattr(_static_fn, wd.DELEGATE_ADAPTER_ATTR) == wd._ADAPTER_STATICMETHOD

    prop = wd._adapt(_prop_fn)
    assert isinstance(prop, property) and prop.fget is _prop_fn
    static = wd._adapt(_static_fn)
    assert isinstance(static, staticmethod) and static.__func__ is _static_fn
    assert wd._adapt(_plain_fn) is _plain_fn


def test_apc_counter_zero_for_assignment_only_class(tmp_path: Path) -> None:
    src = "class Sample:\n    alpha = 1\n    beta = 2\n    gamma = 3\n"
    f = tmp_path / "assign_only.py"
    f.write_text(src, encoding="utf-8")
    points = scan_source(f.read_text(encoding="utf-8"), "src/charlie_work/assign_only.py")
    cls = next(p for p in points if p.kind == "class" and p.identity == "Sample")
    assert cls.member_count == 0


def test_apc_counter_n_for_def_class(tmp_path: Path) -> None:
    src = (
        "class Sample:\n"
        "    def alpha(self): ...\n"
        "    def beta(self): ...\n"
        "    def gamma(self): ...\n"
    )
    f = tmp_path / "def_class.py"
    f.write_text(src, encoding="utf-8")
    points = scan_source(f.read_text(encoding="utf-8"), "src/charlie_work/def_class.py")
    cls = next(p for p in points if p.kind == "class" and p.identity == "Sample")
    assert cls.member_count == 3


def test_orchestratorapp_member_surface_conserved_lexical_plus_installed() -> None:
    tree = parsed(_WORKFLOW_PY)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "OrchestratorApp"
    )
    lexical_names = {
        c.name for c in cls.body if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    lexical_defs = len(lexical_names)

    assert lexical_defs == _apc_orchestratorapp_member_count()

    installed = _installed_delegate_names()
    additions = _post_campaign_surface_additions()
    assert additions <= installed, (
        f"declared post-campaign addition(s) missing from installed delegates: "
        f"{sorted(additions - installed)}"
    )
    moved_delegates = installed - additions
    lexical_additions = _post_campaign_lexical_additions()
    assert lexical_additions <= lexical_names, (
        f"declared lexical addition(s) not defined in the class body: "
        f"{sorted(lexical_additions - lexical_names)}"
    )
    moved_lexical = lexical_names - lexical_additions
    assert len(moved_lexical) + len(moved_delegates) == _PRE_CAMPAIGN_MEMBER_SURFACE

    shadowed = installed & lexical_names
    assert not shadowed, (
        f"installed delegate name(s) also present as lexical defs on "
        f"OrchestratorApp: {sorted(shadowed)}"
    )


def test_delegate_modules_match_pkgutil_and_all_defs_installed() -> None:
    discovered = wd.discover_delegate_modules(_orchestration)
    expected_names = tuple(
        sorted(
            info.name for info in pkgutil.iter_modules(_orchestration.__path__) if not info.ispkg
        )
    )
    assert tuple(m.__name__.rsplit(".", 1)[-1] for m in discovered) == expected_names
    assert discovered, (
        "orchestration package exposes no submodules -- positive control failed; "
        "discovery can no longer prove it attaches anything"
    )

    for module in discovered:
        top_defs = [
            name
            for name, obj in vars(module).items()
            if not (name.startswith("__") and name.endswith("__"))
            and inspect.isfunction(obj)
            and obj.__module__ == module.__name__
        ]
        assert top_defs, f"{module.__name__} declares no top-level defs to install"
        for name in top_defs:
            assert name in vars(OrchestratorApp), (
                f"{name} from {module.__name__} was not installed on OrchestratorApp"
            )
            installed = vars(OrchestratorApp)[name]
            fn = getattr(module, name)
            marker = getattr(fn, wd.DELEGATE_ADAPTER_ATTR, None)
            if marker == wd._ADAPTER_PROPERTY:
                assert isinstance(installed, property) and installed.fget is fn, (
                    f"installed property {name} does not wrap {module.__name__}.{name}"
                )
            elif marker == wd._ADAPTER_STATICMETHOD:
                assert isinstance(installed, staticmethod) and installed.__func__ is fn, (
                    f"installed staticmethod {name} does not wrap {module.__name__}.{name}"
                )
            else:
                assert installed is fn, (
                    f"installed {name} is not the same function object as {module.__name__}.{name}"
                )


def test_discover_positive_control_synthetic_package(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "synthpkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "leaf.py").write_text("def _do_thing(self):\n    return 'done'\n", encoding="utf-8")

    sys.path.insert(0, str(tmp_path))
    importlib.invalidate_caches()
    created: list[str] = []
    try:
        pkg = importlib.import_module("synthpkg")
        created.append("synthpkg")
        modules = wd.discover_delegate_modules(pkg)
        created.extend(m.__name__ for m in modules)
        assert len(modules) == 1
        routes = wd._build_routes(modules)
        assert set(routes) == {"_do_thing"}
    finally:
        sys.path.remove(str(tmp_path))
        for name in created:
            sys.modules.pop(name, None)
        importlib.invalidate_caches()


def test_workflow_cold_import_succeeds_in_subprocess() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import charlie_work.workflow"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_orchestration_is_workflow_free_and_gh_free_in_subprocess() -> None:
    code = (
        "import sys, charlie_work.orchestration\n"
        "assert 'charlie_work.workflow' not in sys.modules, 'workflow imported'\n"
        "assert 'charlie_work.github' not in sys.modules, 'github imported'\n"
        "print('clean')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout
