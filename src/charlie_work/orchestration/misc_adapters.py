from __future__ import annotations

from dataclasses import replace as dataclasses_replace

from charlie_work import host_io_worker
from charlie_work.adapters import AdapterSettings
from charlie_work.fleet_paths import fleet_dir
from charlie_work.test_slots import ROLE_AGENT, arm_env


def _adapter_settings(self, *, adapter: str | None = None) -> AdapterSettings:
    claude = self.config.claude_code
    devin = self.config.devin
    worker = self.config.worker
    api_worker = self.config.api_worker
    resolved_adapter = adapter if adapter is not None else worker.harness
    if resolved_adapter == "devin-shell":
        venv_source = self._resolve(devin.venv_source) if devin.venv_source else None
        worker_env = devin.worker_env
    elif resolved_adapter == "claude-code":
        venv_source = self._resolve(claude.venv_source) if claude.venv_source else None
        worker_env = claude.worker_env
    elif resolved_adapter == "api":
        venv_source = self._resolve(claude.venv_source) if claude.venv_source else None
        worker_env = claude.worker_env
    elif resolved_adapter == "opencode":
        opencode = self.config.opencode
        venv_source = self._resolve(opencode.venv_source) if opencode.venv_source else None
        worker_env = opencode.worker_env
    elif resolved_adapter == "claude-cloud":
        venv_source = None
        worker_env = self.config.cloud.worker_env
    else:
        venv_source = None
        worker_env = {}
    worker_io = self._layout.worker_io.io
    worker_env = {
        **host_io_worker.worker_env(worker_io),
        **arm_env(self.config.test_slots, role=ROLE_AGENT),
        **worker_env,
    }
    host_io_worker.record_cutover(
        fleet_dir(override=self.fleet_dir_override), worker_io, dry_run=self.dry_run
    )
    return AdapterSettings(
        adapter=resolved_adapter,
        dispatch_command=devin.dispatch_command,
        command_timeout_seconds=devin.command_timeout_seconds,
        sessions_dir=self._layout.sessions_dir,
        shell_command=devin.shell_command,
        claude_command=claude.command,
        opencode_command=self.config.opencode.command,
        worktrees_dir=self._layout.worktrees,
        venv_source=venv_source,
        worker_env=worker_env,
        worker_model=(worker.model if resolved_adapter == worker.harness else devin.worker_model),
        materialize_dirs=self.config.dispatch.materialize_dirs,
        dry_run=self.dry_run,
        base_ref=self.config.dispatch.base_ref,
        tee_stream_json=claude.tee_stream_json,
        launch_stagger_seconds=self.config.dispatch.launch_stagger_seconds,
        api_worker_config=api_worker if resolved_adapter == "api" else None,
        config=self.config,
        role="worker" if adapter is None else "",
    )


def _rescue_adapter_settings(self) -> AdapterSettings:
    claude = self.config.claude_code
    rescue_config = dataclasses_replace(
        self.config,
        worker=dataclasses_replace(self.config.worker, model=self.config.rescue.worker_model),
    )
    return AdapterSettings(
        adapter="claude-code",
        sessions_dir=self._layout.sessions_dir,
        claude_command=claude.command,
        worktrees_dir=self._layout.worktrees,
        venv_source=self._resolve(claude.venv_source) if claude.venv_source else None,
        worker_env={
            **host_io_worker.worker_env(self._layout.worker_io.io),
            **arm_env(self.config.test_slots, role=ROLE_AGENT),
            **claude.worker_env,
        },
        materialize_dirs=self.config.dispatch.materialize_dirs,
        dry_run=self.dry_run,
        base_ref=self.config.dispatch.base_ref,
        tee_stream_json=claude.tee_stream_json,
        launch_stagger_seconds=self.config.dispatch.launch_stagger_seconds,
        config=rescue_config,
    )
