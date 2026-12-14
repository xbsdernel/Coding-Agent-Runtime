# Sandbox Resource Limits

This document describes the cgroup v2 resource limits applied to every Docker
sandbox spawned by the Coding-Agent Runtime.  All limits have safe defaults
that prevent a runaway agent from destabilising the host, and each one can be
overridden per-experiment through the `sandbox_limits` field of
`ExperimentConfig`.

---

## Default Limits

| Limit | Default | cgroup v2 knob | Rationale |
|---|---|---|---|
| `memory_limit_mb` | 256 MiB | `memory.max` | Enough for single-file Python tasks; prevents host OOM from agent leaks |
| `cpu_quota_us` | 50 000 µs | `cpu.max` numerator | 50 % of one core per 100 ms period; keeps host responsive under many parallel containers |
| `pids_limit` | 64 | `pids.max` | Generous for a single agent but blocks fork-bomb exploits |
| `network_disabled` | `true` | Docker `--network none` | Prevents data exfiltration and uncontrolled package installs |
| `no_new_privileges` | `true` | `no_new_privs` seccomp flag | Disallows setuid/setgid privilege escalation inside the container |

---

## Per-Experiment Override

Add a `sandbox_limits` block to your experiment YAML / JSON config:

```yaml
experiment_id: my-experiment
model_name: gpt-4o-mini
sandbox_limits:
  memory_limit_mb: 512     # Allow 512 MiB for a larger task
  cpu_quota_us: 100000     # Allow a full core
  pids_limit: 128
  network_disabled: true
  no_new_privileges: true
```

In Python:

```python
from codeagent import ExperimentConfig, SandboxLimits

cfg = ExperimentConfig(
    experiment_id="my-experiment",
    model_name="gpt-4o-mini",
    sandbox_limits=SandboxLimits(memory_limit_mb=512, cpu_quota_us=100_000),
)
```

> **Important**: always keep `network_disabled=True` and `no_new_privileges=True`
> in production runs.  Disabling them weakens the security boundary between the
> agent and the host.

---

## Mapping to Docker SDK Arguments

| `SandboxLimits` field | Docker SDK kwarg | Notes |
|---|---|---|
| `memory_limit_mb` | `mem_limit="256m"` | String accepted by docker-py |
| `cpu_quota_us` | `cpu_quota=50000` | Period is always 100 000 µs |
| `pids_limit` | `pids_limit=64` | Requires cgroup v2 on the host |
| `network_disabled` | `network_disabled=True` | Equivalent to `--network none` |
| `no_new_privileges` | `security_opt=["no-new-privileges"]` | Requires Docker ≥ 1.11 |

---

## Relationship Between `SandboxLimits` and `SandboxConfig`

`SandboxLimits` lives in `ExperimentConfig` (experiment-level, serialisable,
hashed into `config_hash`).  `SandboxConfig` is the runtime object passed to
`DockerSandbox`; it may carry additional transient settings (image name, user).

Use `sandbox_limits_to_config` (ISS-043) — the single supported mapping,
also applied automatically by `codeagent run --experiment-config`:

```python
from codeagent.sandbox import DockerSandbox, sandbox_limits_to_config

sandbox_cfg = sandbox_limits_to_config(cfg.sandbox_limits)
with DockerSandbox(sandbox_cfg) as sb:
    result = sb.exec(["python", "solution.py"])
```

`codeagent run --experiment-config FILE.json` loads an `ExperimentConfig`;
explicit CLI flags override file values, the computed config hash is
printed and persisted in result rows, `hooks_enabled` supports `plan` /
`verify` (default `pytest -q`; `tamper` is rejected loudly because it needs
protected test files unknown to the CLI), and `tools_enabled` is enforced
as a registry allow-list (unknown tool names are rejected).

---

## Tool `run` execution (ISS-036)

`CoreToolRegistry.run()` delegates to a `CommandExecutor`
(`src/codeagent/execution.py`):

- `HostCommandExecutor` — legacy host behaviour (library default for
  trusted callers/tests).
- `SandboxCommandExecutor` — bind-mounts the workspace read-write at
  `/workspace`, runs `/bin/sh -lc` under `timeout --signal=KILL`, caps
  combined output at the observation byte limit, and maps timeout exits
  (124/137) to `killed=True`.

`codeagent run --execution` selects the backend: `auto` (default) uses the
sandbox when Docker is reachable and fails closed otherwise; `sandbox`
requires Docker; `host` is an explicit opt-in. There is no silent host
fallback.

Real execution needs the `docker` Python package (`pip install -e .[sandbox]`,
also included in `.[dev]`) and a reachable daemon. The real path demuxes
container stdout/stderr (`exec_run(demux=True)`). The image must provide
`sh` and GNU `timeout` (the `python:3.12-slim` default does).

On POSIX hosts the sandbox executor runs the container as the host
`uid:gid` by default so the bind-mounted workspace is writable; an
explicitly configured container user is respected unchanged. On Windows,
Docker Desktop file sharing governs mount permissions.

> **Verification status (ISS-047):** daemon integration tests are written
> and stub-verified, but a full daemon run still needs a host with a working
> Docker daemon (`pytest -m docker`). Do not treat stub coverage as daemon
> verification.

## Testing the real Docker path (ISS-044)

Stub-client unit tests (`tests/test_sandbox_docker.py`) run everywhere.
Daemon integration tests are marked `docker` and skip automatically when
Docker is unavailable:

```bash
pytest -m docker tests/test_sandbox_integration.py
```

They verify echo/stderr separation, bind-mount writes, timeout kills, and
`network_disabled`. CI's fast suite deselects them by design.

---

## Security boundary for candidate code (ISS-048)

Candidate-generated code is untrusted in **all** execution paths — the
agent `run` tool, grading, and verification — and runs inside one boundary:

- Writes inside the container's writable layer are disposable and never
  reach the host. The **only** host-visible write surface is the single
  bind-mounted workspace copy (`/workspace`, read-write) created for that
  episode/grade. Nothing else from the host is mounted — no Docker socket,
  no home directory, no repository root beyond the copy.
- `network_disabled=True`, `no_new_privileges=True`, non-root container
  user (aligned to host uid/gid on POSIX), memory/CPU/PID limits from
  `SandboxConfig`, in-container timeouts, and output caps apply uniformly.
- `grade_instance`, `scripts/grade_micro_suite.py` (`--execution`), the
  agent loop's `run` tool, and `VerifyHook` (via the shared episode
  executor) all route through `CommandExecutor`. `auto` fails closed when
  Docker is unavailable; `host` execution is an explicit trusted-only
  opt-in, never a silent fallback.

Sandboxed grading requires a container image containing `python3` and
`pytest` (`--sandbox-image`); the default `python:3.12-slim` does not ship
pytest, and network-disabled containers cannot pip-install at run time.
The CI eval-gate therefore grades the trusted, hand-authored micro-suite
patches with `--execution host` and relies on the `docker`-marked tests
for sandbox-path verification.
