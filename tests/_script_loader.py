from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_script_module(
    script_path: Path,
    module_name: str,
    argv: list[str] | None = None,
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module from {script_path}")

    module = importlib.util.module_from_spec(spec)

    prior_module = sys.modules.get(module_name)
    sys.modules[module_name] = module

    prior_argv: list[str] | None = None
    if argv is not None:
        prior_argv = sys.argv
        sys.argv = argv

    try:
        spec.loader.exec_module(module)
    finally:
        if prior_module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = prior_module
        if prior_argv is not None:
            sys.argv = prior_argv

    return module
