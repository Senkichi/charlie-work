from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from .github_capabilities import (
    Checks,
    Comments,
    Diagnostics,
    Issues,
    Labels,
    Listings,
    Lookups,
    MergeBranch,
    PullRequests,
    RepoMeta,
    Timeline,
    Transport,
    WorkflowRuns,
)

if TYPE_CHECKING:
    from .github import GitHub

_COLLABORATORS: tuple[tuple[str, type], ...] = (
    ("_comments", Comments),
    ("_diagnostics", Diagnostics),
    ("_labels", Labels),
    ("_checks", Checks),
    ("_repo_meta", RepoMeta),
    ("_pull_requests", PullRequests),
    ("_issues", Issues),
    ("_merge_branch", MergeBranch),
    ("_transport", Transport),
    ("_timeline", Timeline),
    ("_workflow_runs", WorkflowRuns),
    ("_lookups", Lookups),
    ("_listings", Listings),
)


def _routable_members(collab_cls: type) -> Iterator[tuple[str, Callable[..., Any]]]:
    for name, member in vars(collab_cls).items():
        if name.startswith("__") and name.endswith("__"):
            continue
        if not callable(member):
            continue
        yield name, member


def _build_routes() -> tuple[dict[str, str], dict[str, Callable[..., Any]]]:
    routes: dict[str, str] = {}
    signature_source: dict[str, Callable[..., Any]] = {}
    for collab_attr, collab_cls in _COLLABORATORS:
        for name, member in _routable_members(collab_cls):
            if name in routes:
                raise ValueError(
                    f"capability routing collision: {name!r} is declared by both "
                    f"{routes[name]!r} and {collab_attr!r}; each routed member must "
                    f"belong to exactly one collaborator (last-writer-wins would "
                    f"silently drop one route otherwise)"
                )
            routes[name] = collab_attr
            signature_source[name] = member
    return routes, signature_source


_ROUTES, _SIGNATURE_SOURCE = _build_routes()


def _make_delegate(name: str, collab_attr: str) -> Callable[..., Any]:
    def _delegate(self: GitHub, *args: Any, **kwargs: Any) -> Any:
        collab = getattr(self, collab_attr)
        return getattr(collab, name)(*args, **kwargs)

    src_fn = _SIGNATURE_SOURCE[name]
    src_fn = getattr(src_fn, "__func__", src_fn)
    functools.wraps(src_fn)(_delegate)
    _delegate.__signature__ = inspect.signature(src_fn)
    return _delegate


def _install_delegates(owner_cls: type) -> None:
    for name, collab_attr in _ROUTES.items():
        if name in owner_cls.__dict__:
            continue
        setattr(owner_cls, name, _make_delegate(name, collab_attr))
