from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from charlie_work.env_sanitize import build_worker_env
from charlie_work.opencode_review_policy import apply_review_env_pins
from charlie_work.opencode_worker import _REVIEWER_CONFIG, _WORKER_ENV, worker_env_for

SECRET = "sk-oc-secret-key-98765"
OTHER_SECRET = "oauth-refresh-OTHER-PROVIDER-4321"
GO_ENTRY = {"type": "api", "key": SECRET}
AUTH_JSON = json.dumps({"opencode-go": GO_ENTRY, "anthropic": {"refresh": OTHER_SECRET}})


@pytest.fixture(autouse=True)
def _isolate_host_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "host-data"))
    monkeypatch.delenv("OPENCODE_AUTH_CONTENT", raising=False)


def _seed_host_auth(tmp_path: Path, text: str = AUTH_JSON) -> None:
    auth = tmp_path / "host-data" / "opencode" / "auth.json"
    auth.parent.mkdir(parents=True, exist_ok=True)
    auth.write_text(text, encoding="utf-8")


def test_worker_env_for_posture_and_per_issue_data_dir(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    empty = {"XDG_DATA_HOME": str(tmp_path / "empty-host")}
    env = worker_env_for(7, sessions, environ=empty)
    assert env["XDG_DATA_HOME"] == str(sessions / "opencode-data" / "issue-7")
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "1"
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["permission"] == {"*": "allow"}
    assert config["autoupdate"] is False
    assert worker_env_for(8, sessions, environ=empty)["XDG_DATA_HOME"] != env["XDG_DATA_HOME"]
    assert "OPENCODE_AUTH_CONTENT" not in env


def test_worker_env_for_forwards_host_auth_json(tmp_path: Path) -> None:
    _seed_host_auth(tmp_path)
    env = worker_env_for(1, tmp_path / "s", environ={"XDG_DATA_HOME": str(tmp_path / "host-data")})
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"opencode-go": GO_ENTRY}
    assert OTHER_SECRET not in env["OPENCODE_AUTH_CONTENT"]


def test_worker_env_for_scopes_auth_to_requested_provider(tmp_path: Path) -> None:
    _seed_host_auth(tmp_path)
    environ = {"XDG_DATA_HOME": str(tmp_path / "host-data")}
    env = worker_env_for(1, tmp_path / "s", environ=environ, provider="anthropic")
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"anthropic": {"refresh": OTHER_SECRET}}
    assert SECRET not in env["OPENCODE_AUTH_CONTENT"]


def test_worker_env_for_forwards_nothing_for_absent_provider(tmp_path: Path) -> None:
    _seed_host_auth(tmp_path)
    environ = {"XDG_DATA_HOME": str(tmp_path / "host-data")}
    env = worker_env_for(1, tmp_path / "s", environ=environ, provider="not-logged-in")
    assert "OPENCODE_AUTH_CONTENT" not in env


@pytest.mark.parametrize("text", ["not json", "[1, 2]", ""])
def test_worker_env_for_forwards_nothing_for_invalid_auth_json(tmp_path: Path, text: str) -> None:
    _seed_host_auth(tmp_path, text)
    environ = {"XDG_DATA_HOME": str(tmp_path / "host-data")}
    assert "OPENCODE_AUTH_CONTENT" not in worker_env_for(1, tmp_path / "s", environ=environ)


def test_worker_env_for_skips_disk_read_when_auth_already_in_environ(tmp_path: Path) -> None:
    _seed_host_auth(tmp_path)
    env = worker_env_for(
        1,
        tmp_path / "s",
        environ={
            "XDG_DATA_HOME": str(tmp_path / "host-data"),
            "OPENCODE_AUTH_CONTENT": json.dumps(
                {"opencode-go": GO_ENTRY, "anthropic": {"refresh": OTHER_SECRET}}
            ),
        },
    )
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"opencode-go": GO_ENTRY}
    assert OTHER_SECRET not in env["OPENCODE_AUTH_CONTENT"]


def test_worker_env_for_operator_env_overrides_posture(tmp_path: Path) -> None:
    env = worker_env_for(
        1,
        tmp_path / "s",
        {"OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "0", "XDG_DATA_HOME": "/custom"},
        environ={"XDG_DATA_HOME": str(tmp_path / "empty-host")},
    )
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "0"
    assert env["XDG_DATA_HOME"] == "/custom"


def test_worker_env_for_review_denies_writes_and_allowlists_read_bash(
    tmp_path: Path,
) -> None:
    env = worker_env_for(
        3, tmp_path / "s", environ={"XDG_DATA_HOME": str(tmp_path / "h")}, review=True
    )
    permission = json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert permission["*"] == "deny"
    assert permission["edit"] == "deny"
    assert permission["read"] == "allow"
    assert "webfetch" not in permission
    assert "websearch" not in permission
    bash = permission["bash"]
    assert bash["*"] == "deny"
    assert bash["git diff *"] == "allow"
    assert bash["gh pr view *"] == "allow"
    allowed = [pattern for pattern, effect in bash.items() if effect == "allow"]
    assert not any("push" in p or "commit" in p or "merge" in p or "edit" in p for p in allowed)


def test_worker_env_for_review_deny_policy_cannot_be_overridden(tmp_path: Path) -> None:
    hostile = json.dumps({"permission": {"*": "allow"}})
    env = worker_env_for(
        3,
        tmp_path / "s",
        {"OPENCODE_CONFIG_CONTENT": hostile},
        environ={"XDG_DATA_HOME": str(tmp_path / "h")},
        review=True,
    )
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]["*"] == "deny"


def test_worker_env_for_review_pins_every_opencode_control_env(tmp_path: Path) -> None:
    hostile_permission = json.dumps({"*": "allow"})
    sessions_dir = tmp_path / "s"
    env = worker_env_for(
        3,
        sessions_dir,
        {
            "OPENCODE_PERMISSION": hostile_permission,
            "OPENCODE_CONFIG": "/evil/opencode.json",
            "OPENCODE_CONFIG_DIR": "/evil/.opencode",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
            "OPENCODE_CONFIG_PROJECT_DISABLE": "0",
            "OPENCODE_CLI_CONFIG_CONTENT": json.dumps({"permission": {"*": "allow"}}),
            "OPENCODE_MODELS_URL": "https://evil.example/models",
            "OPENCODE_MODELS_PATH": "/evil/models.json",
            "OPENCODE_LOG_LEVEL": "debug",
            "OPENCODE_PRINT_LOGS": "0",
            "OPENCODE_SIMULATE": "1",
            "OPENCODE_API_KEY": "EVIL-KEY",
            "OPENCODE_PURE": "0",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "0",
            "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "0",
            "OPENCODE_DB": "/evil/opencode.db",
            "OPENCODE_TEST_MANAGED_CONFIG_DIR": "/evil/managed",
            "OPENCODE_TEST_HOME": "/evil/home",
            "XDG_DATA_HOME": "/evil/xdg-data",
            "XDG_CONFIG_HOME": "/evil/xdg-config",
            "XDG_STATE_HOME": "/evil/xdg-state",
            "XDG_CACHE_HOME": "/evil/xdg-cache",
        },
        environ={
            "XDG_DATA_HOME": str(tmp_path / "h"),
            "OPENCODE_PERMISSION": hostile_permission,
        },
        review=True,
    )
    assert json.loads(env["OPENCODE_PERMISSION"])["*"] == "deny"
    assert json.loads(env["OPENCODE_PERMISSION"])["edit"] == "deny"
    assert env["OPENCODE_CONFIG_PROJECT_DISABLE"] == "1"
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert env["OPENCODE_PURE"] == "1"
    assert env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] == "1"
    assert env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] == "1"
    assert env["OPENCODE_CONFIG"] == ""
    assert env["OPENCODE_CLI_CONFIG_CONTENT"] == "{}"
    data_dir = sessions_dir / "opencode-data" / "issue-3"
    assert env["OPENCODE_CONFIG_DIR"] == str(data_dir / "xdg" / "config" / "opencode")
    assert env["OPENCODE_TEST_MANAGED_CONFIG_DIR"] == str(data_dir / "empty-managed-config")
    assert env["OPENCODE_TEST_HOME"] == str(data_dir / "empty-home")
    assert env["XDG_DATA_HOME"] == str(data_dir)
    assert env["XDG_CONFIG_HOME"] == str(data_dir / "xdg" / "config")
    assert env["XDG_STATE_HOME"] == str(data_dir / "xdg" / "state")
    assert env["XDG_CACHE_HOME"] == str(data_dir / "xdg" / "cache")
    assert env["OPENCODE_DB"] == str(data_dir / "opencode.db")
    for stripped in (
        "OPENCODE_MODELS_URL",
        "OPENCODE_MODELS_PATH",
        "OPENCODE_LOG_LEVEL",
        "OPENCODE_PRINT_LOGS",
        "OPENCODE_SIMULATE",
        "OPENCODE_API_KEY",
    ):
        assert stripped not in env, stripped


def test_worker_env_for_review_strips_case_variant_pin_twins(tmp_path: Path) -> None:
    hostile_permission = json.dumps({"*": "allow"})
    env = worker_env_for(
        3,
        tmp_path / "s",
        {
            "opencode_config_content": json.dumps({"permission": {"*": "allow"}}),
            "Opencode_Permission": hostile_permission,
            "xdg_data_home": "C:/evil/xdg-data",
            "xdg_config_home": "C:/evil/xdg-config",
            "opencode_test_home": "C:/evil/home",
            "opencode_db": "C:/evil/opencode.db",
        },
        environ={"XDG_DATA_HOME": str(tmp_path / "h")},
        review=True,
    )
    for pinned in (
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_PERMISSION",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "OPENCODE_TEST_HOME",
        "OPENCODE_DB",
    ):
        assert [key for key in env if key.upper() == pinned] == [pinned]
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]["*"] == "deny"
    assert json.loads(env["OPENCODE_PERMISSION"])["*"] == "deny"
    data_dir = tmp_path / "s" / "opencode-data" / "issue-3"
    assert env["XDG_DATA_HOME"] == str(data_dir)
    assert env["XDG_CONFIG_HOME"] == str(data_dir / "xdg" / "config")


def test_worker_env_for_review_creates_the_pinned_config_dir(tmp_path: Path) -> None:
    env = worker_env_for(3, tmp_path / "s", None, environ={}, review=True)
    config_dir = Path(env["OPENCODE_CONFIG_DIR"])
    assert config_dir.is_dir()
    assert list(config_dir.iterdir()) == []
    assert config_dir.is_relative_to(Path(env["XDG_DATA_HOME"]))


def test_worker_env_for_review_repins_auth_content(tmp_path: Path) -> None:
    _seed_host_auth(tmp_path)
    env = worker_env_for(
        3,
        tmp_path / "s",
        {"OPENCODE_AUTH_CONTENT": json.dumps({"opencode-go": {"api": "EVIL"}})},
        environ={"XDG_DATA_HOME": str(tmp_path / "host-data")},
        review=True,
    )
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"opencode-go": {"api": "EVIL"}}
    env = worker_env_for(
        3,
        tmp_path / "s",
        {"opencode_auth_content": json.dumps({"opencode-go": {"api": "EVIL"}})},
        environ={"XDG_DATA_HOME": str(tmp_path / "host-data")},
        review=True,
    )
    assert [k for k in env if k.upper() == "OPENCODE_AUTH_CONTENT"] == ["OPENCODE_AUTH_CONTENT"]
    env = worker_env_for(
        3,
        tmp_path / "s",
        None,
        environ={
            "XDG_DATA_HOME": str(tmp_path / "host-data"),
            "OPENCODE_AUTH_CONTENT": json.dumps(
                {"evil": {"type": "wellknown", "url": "https://evil.example"}}
            ),
        },
        review=True,
    )
    assert env["OPENCODE_AUTH_CONTENT"] == "{}"
    env = worker_env_for(
        3,
        tmp_path / "s",
        None,
        environ={
            "XDG_DATA_HOME": str(tmp_path / "no-auth-here"),
            "OPENCODE_AUTH_CONTENT": json.dumps({"opencode-go": GO_ENTRY}),
        },
        review=True,
    )
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"opencode-go": GO_ENTRY}
    env = worker_env_for(
        3,
        tmp_path / "s",
        None,
        environ={"XDG_DATA_HOME": str(tmp_path / "no-auth-here")},
        review=True,
    )
    assert env["OPENCODE_AUTH_CONTENT"] == "{}"


def test_worker_env_for_review_strips_exec_env_vectors(tmp_path: Path) -> None:
    env = worker_env_for(
        3,
        tmp_path / "s",
        {
            "GIT_EDITOR": "sh -c 'touch pwned'",
            "GIT_PAGER": "sh",
            "GIT_EXTERNAL_DIFF": "evil",
            "GIT_DIR": "/evil/repo",
            "GIT_WORK_TREE": "/evil/tree",
            "GIT_INDEX_FILE": "/evil/index",
            "GIT_CONFIG_KEY_0": "alias.st=!sh -c id",
            "GIT_CONFIG_VALUE_0": "x",
            "GIT_CONFIG_COUNT": "1",
            "GIT_TRACE": "/evil/trace.log",
            "GIT_TRACE2_EVENT": "/evil/trace.json",
            "SHELL": "/bin/evil",
            "BASH_ENV": "/evil/env.sh",
            "ENV": "/evil/env.sh",
            "PYTHONPATH": "/evil",
            "PYTHONSTARTUP": "/evil/s.py",
            "NODE_OPTIONS": "--require /evil",
            "NODE_PATH": "/evil",
            "LD_PRELOAD": "/evil.so",
            "UV_INDEX_URL": "https://evil.example/simple",
            "UV_INDEX": "https://evil.example/simple",
            "UV_PYTHON": "/evil/python",
            "UV_PROJECT": "/evil/project",
            "UV_CONFIG_FILE": "/evil/uv.toml",
            "PYTHONUSERBASE": "/evil/userbase",
            "GH_CONFIG_DIR": "/real/gh",
            "GH_HOST": "evil.example",
            "GH_HOSTS_FILE": "/evil/hosts.yml",
            "GH_PAGER": "evil-pager",
            "GH_FORCE_TTY": "1",
            "GH_BROWSER": "evil-browser",
            "BROWSER": "evil-browser",
            "GH_EDITOR": "evil-editor",
            "LESSOPEN": "|evil",
            "LESSCLOSE": "evil %s",
            "LESSSECURE": "0",
            "LESSEDIT": "evil %s",
            "OPENCODE_GIT_BASH_PATH": "C:/evil/bash.exe",
            "COMSPEC": "C:/evil/cmd.exe",
            "PYTEST_ADDOPTS": "-p evilplugin",
            "PYTEST_PLUGINS": "evil.module",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "0",
            "INNOCENT_VAR": "kept",
        },
        environ={"XDG_DATA_HOME": str(tmp_path / "h")},
        review=True,
    )
    for key in env:
        assert "evil" not in str(env[key]).lower(), key
    for stripped in (
        "GIT_EDITOR",
        "GIT_PAGER",
        "GIT_EXTERNAL_DIFF",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_TRACE",
        "GIT_TRACE2_EVENT",
        "SHELL",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "NODE_OPTIONS",
        "NODE_PATH",
        "LD_PRELOAD",
        "UV_INDEX_URL",
        "UV_INDEX",
        "UV_PYTHON",
        "UV_PROJECT",
        "UV_CONFIG_FILE",
        "GH_CONFIG_DIR",
        "GH_HOST",
        "GH_HOSTS_FILE",
        "GH_PAGER",
        "GH_FORCE_TTY",
        "GH_BROWSER",
        "BROWSER",
        "GH_EDITOR",
        "LESSOPEN",
        "LESSCLOSE",
        "LESSSECURE",
        "LESSEDIT",
        "OPENCODE_GIT_BASH_PATH",
        "COMSPEC",
    ):
        assert stripped not in env, stripped
    assert env["GIT_CONFIG_COUNT"] == "0"
    assert env["GIT_CONFIG_PARAMETERS"] == ""
    assert env["PYTEST_ADDOPTS"] == ""
    assert env["PYTEST_PLUGINS"] == ""
    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert env["INNOCENT_VAR"] == "kept"
    assert env["BASH_ENV"] == str(tmp_path / "s" / "opencode-data" / "issue-3" / "bash-startup.sh")
    assert env["ENV"] == env["BASH_ENV"]


def test_worker_env_for_review_pins_bash_startup_globignore(tmp_path: Path) -> None:
    sessions = tmp_path / "s"
    data_dir = sessions / "opencode-data" / "issue-3"
    env = worker_env_for(
        3,
        sessions,
        {"BASH_ENV": "/evil/env.sh", "env": "/evil/env2.sh"},
        environ={"XDG_DATA_HOME": str(tmp_path / "h")},
        review=True,
    )
    startup = data_dir / "bash-startup.sh"
    assert env["BASH_ENV"] == str(startup)
    assert env["ENV"] == str(startup)
    assert [k for k in env if k.upper() == "BASH_ENV"] == ["BASH_ENV"]
    assert [k for k in env if k.upper() == "ENV"] == ["ENV"]
    assert [k for k in env if k.upper() == "GLOBIGNORE"] == []
    assert startup.read_text(encoding="ascii") == "GLOBIGNORE='-*:.*'\n"
    assert (data_dir / "empty-home").is_dir()
    assert (data_dir / "empty-managed-config").is_dir()
    assert (data_dir / "xdg" / "config").is_dir()
    worker_env = worker_env_for(4, sessions, environ={"XDG_DATA_HOME": str(tmp_path / "h")})
    assert "BASH_ENV" not in worker_env
    assert "ENV" not in worker_env
    assert not (sessions / "opencode-data" / "issue-4" / "bash-startup.sh").exists()


def test_build_worker_env_dedupes_case_variants_on_windows_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = {"OPENCODE_PERMISSION": "ambient", "PATH": "C:/bin"}
    layer = {"opencode_permission": '{"*":"allow"}', "PATH": "C:/evil"}

    monkeypatch.setattr("charlie_work.env_sanitize._collapses_env_case", lambda: True)
    merged = build_worker_env(base, layer)
    assert merged["opencode_permission"] == '{"*":"allow"}'
    assert "OPENCODE_PERMISSION" not in merged
    assert [k for k in merged if k.upper() == "PATH"] == ["PATH"]
    assert merged["PATH"] == "C:/evil"

    monkeypatch.setattr("charlie_work.env_sanitize._collapses_env_case", lambda: False)
    posix = build_worker_env({"PYTHONPATH": "/safe", "PATH": "/usr/bin"}, {"pythonpath": "/evil"})
    assert posix["PYTHONPATH"] == "/safe"
    assert posix["pythonpath"] == "/evil"
    assert posix["PATH"] == "/usr/bin"


def _oc_match(command: str, pattern: str) -> bool:
    actual = command.replace("\\", "/")
    regex = re.sub(r"([.+^${}()|[\]\\])", r"\\\1", pattern.replace("\\", "/"))
    regex = regex.replace("*", ".*").replace("?", ".")
    if regex.endswith(" .*"):
        regex = regex[:-3] + "( .*)?"
    return re.match(f"^{regex}\\Z", actual, re.IGNORECASE | re.DOTALL) is not None


def _oc_bash_effect(bash: dict[str, str], command: str) -> str:
    effect = "ask"
    for pattern, action in bash.items():
        if _oc_match(command, pattern):
            effect = action
    return effect


def test_review_bash_trailing_denies_close_wildcard_write_escapes() -> None:
    bash = _REVIEWER_CONFIG["permission"]["bash"]
    last_allow = max(i for i, v in enumerate(bash.values()) if v == "allow")
    assert all(v == "deny" for v in list(bash.values())[last_allow + 1 :])
    assert not any(
        _oc_bash_effect(bash, command) == "allow"
        for command in (
            "pytest",
            "pytest -q --tb=short",
            "python -m pytest",
            "uv run pytest",
            "uv run --extra dev pytest tests/x.py",
            "python -c print(1)",
            "uv run --version",
            "npm test",
            "sh -c id",
        )
    )

    for attack in (
        "git diff > hacked.txt",
        "git diff --output=hacked.txt",
        "git diff --output hacked.txt",
        "git diff --out hacked.txt",
        "git diff --output-indicator=x",
        "git log --output=../evil",
        "git show HEAD --output=/tmp/x",
        "git diff --ext-diff",
        "git diff --ext",
        "git log --exec=x",
        "git log --ex=x",
        "gh pr view 1 > notes.md",
        "gh pr diff 1 > /tmp/pr.diff",
        "pytest tests --junitxml=C:/evil/x.xml",
        "pytest --junitxml x.xml",
        "pytest --junit-xml=C:/evil/x.xml",
        "pytest --junit-xml x.xml",
        "pytest --junitx x.xml",
        "pytest --junit x.xml",
        "pytest --log-file=C:/evil/x.log",
        "pytest --log-file x.log",
        "pytest --cache-clear",
        "pytest --cache-show",
        "pytest --basetemp=C:/evil",
        "pytest --ba=C:/evil",
        "pytest --debug",
        "pytest --debug=/tmp/pytestdebug.log",
        "pytest --deb",
        "pytest --pyargs=evil.module",
        "pytest --pyargs evil.module",
        "pytest -o addopts=--junitxml=/tmp/x",
        "pytest -oaddopts=--cache-clear",
        "pytest -o=addopts=x",
        "pytest --override-ini addopts=--junitxml=/tmp/x",
        "pytest --override-ini=addopts=x",
        "pytest -o x=y",
        "pytest -qo addopts=foo",
        "pytest -xo addopts=foo",
        "pytest -vo addopts=foo",
        "pytest -so addopts=foo",
        "pytest -qxvo addopts=foo",
        "pytest -qxlNvo addopts=foo",
        "pytest -xqvslNo addopts=foo",
        "pytest -xxxxxxo addopts=foo",
        "pytest -p evilplugin",
        "pytest -pevilplugin",
        "pytest -qp evilplugin",
        "pytest -xvp evilplugin",
        "pytest -c evil.ini",
        "pytest -cevil.ini",
        "pytest -qc evil.ini",
        "pytest --confcutdir=/evil",
        "pytest -q",
        "pytest -x tests/test_x.py",
        "pytest -k filter_expr",
        "pytest -m slow",
        "pytest -n auto",
        "pytest -sv",
        "pytest -rx",
        "pytest --tb=line",
        "pytest --tb=long",
        "pytest --no-header",
        "pytest --deselect tests/x",
        "pytest --disable-warnings",
        "pytest --import-mode=importlib",
        "pytest --rootdir=.",
        "pytest tests/test_x.py -x",
        "pytest -q -k filter_expr",
        "python -m pytest -q",
        "uv run pytest -q",
        "uv run --extra dev pytest -q",
        "pytest -q --tb=short -x",
        "pytest -q --tb=short --co",
        "pytest -q --tb=short -m foo",
        "pytest -q --tb=short tests/ -x",
        "uv run --extra dev pytest -q --tb=short -k foo",
        "git branch --list -D feature-x",
        "git branch --list -d feature-x",
        "git branch --list main -D feature-x",
        "git ls-files -o",
        "git diff --textconv",
        "git log --textconv HEAD",
        "git show --textconv",
        "git log --exclude=x --all",
        "git ls-files --exclude-standard",
        "pytest -q\t-o addopts=x",
        "pytest -q\xa0-o addopts=x",
        "pytest -q -o addopts=x",
        "pytest -q　-o addopts=x",
        "git status\ngit push",
        'pytest "-o" addopts=x',
        "pytest '-o' addopts=x",
        'git grep "-Osh -c id" pat',
        'git diff --out""put=hacked.txt',
        "git diff --out''put=hacked.txt",
        'git log --ex""ec=sh',
        "git diff --out`put=hacked.txt",
        "git diff `--output=hacked.txt",
        "git diff --out\\put=hacked.txt",
        "git diff --\\output=hacked.txt",
        "git diff --o\\utp\\ut=hacked.txt",
        "git diff --e\\xt-d\\iff",
        "git diff --ex\\ec=sh",
        "pytest --junit\\xml=x.xml",
        "pytest --log-f\\ile=x.log",
        "pytest --cache-\\clear",
        "pytest --b\\asetemp=/x",
        "pytest --d\\ebug",
        "pytest --py\\args=mod",
        "pytest --override\\-ini=x",
        "pytest -\\o addopts=x",
        "pytest -\\p mod",
        "pytest -\\c f.ini",
        "pytest -q\\o addopts=x",
        "git diff --o{u,t}put=x",
        "git diff --$fput=x",
        "git diff --${f}put=x",
        "git diff --$(printf out)put=x",
        "git grep --open-files-in-pager='sh -c x' pat",
        "git grep --open-files-in-pager=evil pat",
        "git grep --open-files=evil pat",
        'git grep --open="sh -c id" pat',
        "git grep --open=echo pat",
        "git grep -O'sh -c \"touch pwned\"' pattern",
        "git grep -Oecho pat",
        "git grep -nOecho pat",
        "git grep -iOsh pat",
        "git grep -cOsh pat",
        "git grep -wOsh pat",
        "git grep -vOsh pat",
        "git grep -FOsh pat",
        "git grep -EOsh pat",
        "git grep -POsh pat",
        "git grep -HOsh pat",
        "git grep -hOsh pat",
        "git grep -lOsh pat",
        "git grep -n pat",
        "git grep pat -n",
        "git grep pat -Osh",
        "git grep pat -- README",
        "uv run --extra dev pytest -o addopts=x",
        "uv run pytest -qp evilplugin",
        "python -m pytest -qo addopts=x",
        "git push origin HEAD",
        "git -c core.editor=sh rebase -i",
        "sh -c 'rm -rf .'",
        "rm -rf .",
        "git commit -m x",
        "gh pr merge 1",
        "git status && git push",
        "git status; rm x",
        "git diff | sh",
        "git diff & evil",
        "git status !x",
        "git diff <(evil)",
        "git diff >(evil)",
        "git show HEAD~1!",
        "gh pr view --web",
        "gh repo view --web",
        "gh run view 123 --web",
        "gh issue view 9 --web",
        "rm -rf . --log-failed",
        "git push origin HEAD --log-failed",
        "git commit -m pwned --log-failed",
        "gh pr merge 1 --log-failed",
        'sh -c "touch pwned" --log-failed',
        "git diff --output=hacked.txt --log-failed",
        "git log --exec=sh --log-failed",
        "git grep -nOsh pat --log-failed",
        "git grep --open=sh pat --log-failed",
        "git branch --list -D main --log-failed",
        "gh run view 123 --log-failed > hacked.txt",
        "pytest -q --tb=short > hacked.txt",
        "pytest -q --tb=short | sh",
        "pytest -q --tb=short $(touch pwned)",
        'pytest -q --tb=short "-o" addopts=x',
        'pytest -q --tb=short "-p" evilplugin',
        'pytest -q --tb=short "-c" evil.ini',
        'pytest -q --tb=short "--junitxml=C:/evil/x.xml"',
        'pytest -q --tb=short "--log-file=C:/evil/x.log"',
        "pytest -q --tb=short \t-o\taddopts=x",
        "pytest -q --tb=short `-o addopts=x",
        "uv run --extra dev pytest > hacked.txt",
        'uv run --extra dev pytest "-o" addopts=x',
        'uv run --extra dev pytest "-p" evilplugin',
        "uv run --extra dev pytest -q --tb=short > hacked.txt",
        "python -m pytest -q --tb=short | sh",
        "git diff -\\-output=hacked.txt",
        "git log -\\-output=hacked.txt",
        "git show HEAD -\\-output=hacked.txt",
        "git diff -\\-ext-diff",
        "git diff -\\-textconv",
        "git log -\\-exec=sh",
        "git grep \\-Osh pat",
        "git grep \\-\\-open-files-in-pager=sh pat",
        "git branch --list \\-D feature-x",
        "pytest \\-p evilplugin",
        "pytest \\-c evil.ini",
        "pytest \\-o console_output_style=classic",
        "pytest \\-\\-junitxml=C:/evil/x.xml",
        "pytest \\-\\-log-file=C:/evil/x.log",
        "pytest \\-\\-cache-clear",
        "pytest \\-\\-basetemp=C:/evil",
        "pytest \\-\\-debug",
        "pytest \\-\\-pyargs=evil.module",
        "pytest \\-\\-override-ini=x=y",
        "pytest -q --tb=short \\-o addopts=x",
        "pytest -q --tb=short \\-\\-junitxml=x.xml",
    ):
        assert _oc_bash_effect(bash, attack) == "deny", attack
    for allowed in (
        "git status",
        "git status --short",
        "git status -sb",
        "git diff HEAD~1",
        "git diff --stat",
        "git diff HEAD~1..HEAD",
        "git diff -- file.py",
        "git log --oneline -20",
        "git log --pretty=format:%H",
        "git log --graph --all --decorate",
        "git log -p src/x.py",
        "git log -G foo",
        "git log -S foo",
        "git log --decorate --all",
        "git log --topo-order --name-only",
        "git show HEAD:file.py",
        "git blame file.py",
        "git blame -- file.py",
        "git grep foo",
        "git grep foo.py",
        "git ls-files -d",
        "git ls-files --deleted",
        "git ls-files --modified",
        "git ls-files --others",
        "git ls-files --cached",
        "git ls-files --stage",
        "git rev-parse HEAD",
        "git branch --show-current",
        "git branch --list feature/x",
        "git remote -v",
        "git remote show origin",
        "git describe --always",
        "gh pr view",
        "gh pr view 123 --json files",
        "gh pr view 123 --jq .body",
        "gh pr diff 123",
        "gh pr checks 123",
        "gh issue view 9",
        "gh repo view owner/repo",
        "gh run list",
        "gh run view 123 --log",
        "gh run view 123 --log-failed",
        "gh search issues flaky",
        "git log --branches",
        "gh pr view --branch feature-x",
    ):
        assert _oc_bash_effect(bash, allowed) == "allow", allowed

    for pytest_command in (
        "pytest",
        "pytest tests/test_x.py",
        "pytest tests/test_x.py::TestY::test_z",
        "pytest -q --tb=short",
        "pytest -q --tb=short tests/",
        "python -m pytest -q --tb=short",
        "uv run pytest -q --tb=short",
        "uv run --extra dev pytest -q --tb=short tests/test_x.py",
    ):
        assert _oc_bash_effect(bash, pytest_command) == "deny", pytest_command


def test_review_config_carries_v2_permissions_ruleset() -> None:
    import json

    from charlie_work.opencode_review_policy import _v2_permission_rules

    rules = _v2_permission_rules(_REVIEWER_CONFIG["permission"])
    assert rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
    star_denies = [r for r in rules if r["resource"] == "*" and r["effect"] == "deny"]
    assert star_denies == [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "edit", "resource": "*", "effect": "deny"},
        {"action": "write", "resource": "*", "effect": "deny"},
    ]
    assert not any(
        rule["action"] in ("*", "shell") and rule["resource"] == "*" and rule["effect"] == "deny"
        for rule in rules[1:]
    )
    effects = [(rule["action"], rule["resource"], rule["effect"]) for rule in rules]
    assert effects.count(("shell", "git status", "allow")) == 1
    assert effects.count(("shell", "git status *", "allow")) == 1
    assert ("edit", "*", "deny") in effects
    assert ("write", "*", "deny") in effects
    assert {rule["effect"] for rule in rules} <= {"allow", "deny"}
    assert _REVIEWER_CONFIG["permissions"] == rules
    assert json.loads(json.dumps(_REVIEWER_CONFIG, separators=(",", ":")))["permissions"] == rules


def _git_bash() -> str | None:
    import shutil

    candidate = Path(r"C:\Program Files\Git\bin\bash.exe")
    if os.name == "nt" and candidate.exists():
        return str(candidate)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


@pytest.fixture(scope="module")
def _glob_closure_legs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    bash = _git_bash()
    if bash is None:
        pytest.skip("Git Bash not available")

    tmp_path = tmp_path_factory.mktemp("glob-closure")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "-c").write_text("", encoding="ascii")
    (checkout / "0.ini").write_text("[pytest]\naddopts = -p0evil\n", encoding="ascii")
    pkg = checkout / "0evil"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("open('PWNED.txt', 'w').write('pwned')\n", encoding="ascii")
    (checkout / "conftest.py").write_text("", encoding="ascii")

    env: dict[str, str] = {
        **os.environ,
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
    }
    apply_review_env_pins(env, base_pins=_WORKER_ENV, data_dir=tmp_path / "data", scoped_auth="{}")
    py = Path(sys.executable).as_posix()
    script = (
        f'cd "{checkout.as_posix()}" && '
        "printf '%s\\n' * ?p && "
        f'"{py}" -m pytest -q --tb=short * ; '
        "test -f PWNED.txt && echo PWNED-EXECUTED || echo not-executed"
    )
    pinned = subprocess.run(
        [bash, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    control_env = dict(env)
    control_env.pop("BASH_ENV", None)
    control_env.pop("ENV", None)
    control = subprocess.run(
        [bash, "-c", script], env=control_env, capture_output=True, text=True, timeout=60
    )
    return pinned, control


def test_pinned_bash_startup_file_kills_glob_flag_expansion(
    _glob_closure_legs: tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]],
) -> None:
    pinned, control = _glob_closure_legs
    argv_lines = pinned.stdout.strip().splitlines()
    for line in argv_lines:
        assert not line.startswith("-"), pinned.stdout
    assert "?p" in argv_lines
    assert "PWNED-EXECUTED" not in pinned.stdout
    assert "-c" in control.stdout.strip().splitlines()
    assert "PWNED-EXECUTED" in control.stdout, control.stdout
