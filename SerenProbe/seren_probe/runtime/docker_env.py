"""
serenprobe.docker_env
════════════════════════════════════════════════════════════════════════

Manages the Docker lifecycle for Seren live-store test environments.

Provides:
  - ``DockerEnv`` context manager: build → start → wait-healthy → yield
    → stop → remove.  The caller runs evals inside the context.
  - ``container_status()``: lightweight health check without managing
    the container's lifetime (useful when the container is started
    externally).

The image is expected to contain SerenMemory, SerenLoci, and
SerenCorpusCallosum - no eval dashboard.  Eval runs from here.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx
import yaml

logger = logging.getLogger(__name__)

# ── Where SerenProbe keeps its state ──────────────────────────────────
# Topology state, eval results, corpus captures and saved docker configs all live
# under ONE state dir. It used to be Path.home() / ".seren-probe", frozen into
# module constants at import time -- which is fine for one Probe per box and wrong
# the moment a box runs two clusters (2026-09-25: every Seren service is moving to
# per-install roots, ~/seren/<install>/stores/<service>). Two Probes sharing one
# topology_state.json means each one "adopts" the other's pod on restart, and
# captures from one fleet get staleness-checked against the other's seed times.
#
# So the paths are RESOLVED PER CALL, never frozen at import: config and env are
# applied at startup (create_app -> configure_state_dir), after this module may
# already have been imported, and a path captured at import would quietly ignore
# them.
#
# Precedence for the state dir (first set wins):
#   1. SEREN_PROBE_STATE_DIR env var
#   2. storage.state_dir from seren-probe.yaml (via configure_state_dir)
#   3. ~/.seren-probe  -- the historical default; a bare install is unchanged
_DEFAULT_STATE_DIR = "~/.seren-probe"
STATE_DIR_ENV = "SEREN_PROBE_STATE_DIR"

# The docker configs dir predates the state dir and was spelled differently
# (".serenprobe", no hyphen). SERENPROBE_DOCKER_CONFIG_DIR is its old explicit
# override and still wins outright.
DOCKER_CONFIG_DIR_ENV = "SERENPROBE_DOCKER_CONFIG_DIR"
_LEGACY_DOCKER_CONFIG_DIR = "~/.serenprobe/docker_configs"

_configured_state_dir: str = ""


def configure_state_dir(value: Optional[str]) -> None:
    """Set the state dir from config (storage.state_dir). Empty/None = not
    configured, which means the env var or the historical default decides."""
    global _configured_state_dir
    _configured_state_dir = (value or "").strip()


def _explicit_state_dir() -> str:
    """The state dir someone actually CHOSE (env, then config), or "" if nobody did.
    The distinction matters for the legacy docker-configs fallback below."""
    return os.environ.get(STATE_DIR_ENV, "").strip() or _configured_state_dir


def state_dir() -> Path:
    """Where Probe keeps topology state, eval results and corpus captures.
    ~ is expanded; an absolute path is used as-is."""
    return Path(os.path.expanduser(_explicit_state_dir() or _DEFAULT_STATE_DIR))


def docker_config_dir() -> Path:
    """Where saved docker deployment configs live.

    Precedence:
      1. SERENPROBE_DOCKER_CONFIG_DIR -- the old explicit override, unchanged
      2. <state_dir>/docker_configs, if the state dir was configured (env or yaml)
      3. ~/.serenprobe/docker_configs, if it EXISTS -- don't strand configs an
         operator already saved there before the state dir existed
      4. <state_dir>/docker_configs (i.e. ~/.seren-probe/docker_configs)

    A configured state dir beats the legacy dir on purpose: per-install isolation
    is the whole reason to configure one, and silently reaching back into a shared
    home-dir location would undo it.

    Not created here. The old import-time mkdir planted ~/.serenprobe on every box
    that merely imported the package; save_config() creates what it writes, and
    every reader already tolerates a missing dir.
    """
    if v := os.environ.get(DOCKER_CONFIG_DIR_ENV):
        return Path(os.path.expanduser(v))
    if explicit := _explicit_state_dir():
        return Path(os.path.expanduser(explicit)) / "docker_configs"
    legacy = Path(os.path.expanduser(_LEGACY_DOCKER_CONFIG_DIR))
    if legacy.is_dir():
        return legacy
    return state_dir() / "docker_configs"


def state_file() -> Path:
    return state_dir() / "topology_state.json"


def results_file() -> Path:
    return state_dir() / "eval_results.json"


def active_config_file() -> Path:
    return state_dir() / "active_config.json"


def save_active_config(source: Optional[dict], text: Optional[str] = None) -> None:
    """Which bundle and config are active, so a restart re-reads the choice:
    the bundle is on disk, so nothing is lost by remembering it. None forgets
    it (a plain upload took over, and an uploaded text was never persisted
    without a pod). Best-effort, like every other state file here."""
    p = active_config_file()
    try:
        if source and source.get("bundle"):
            p.parent.mkdir(parents=True, exist_ok=True)
            choice = {"bundle": source["bundle"], "config_name": source.get("config_name"),
                      "edited": bool(source.get("edited"))}
            if text and source.get("edited"):
                choice["text"] = text            # the knobs as turned in the editor; the data is in the bundle
            p.write_text(json.dumps(choice), encoding="utf-8")
        elif p.exists():
            p.unlink()
    except OSError as exc:
        logging.getLogger(__name__).warning("could not save the active config choice: %s", exc)


def load_active_config() -> Optional[dict]:
    p = active_config_file()
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("bundle") else None


def captures_file() -> Path:
    return state_dir() / "corpus_captures.json"


# ── Config management ─────────────────────────────────────────────────
# Docker configs are stored as subdirectories under docker_config_dir(), each
# containing a Dockerfile and optional docker-compose.yml / metadata.

@dataclass
class DockerDeployConfig:
    """A named Docker deployment configuration.

    Each config lives in its own subdirectory under docker_config_dir():
        <docker_config_dir()>/<name>/
            Dockerfile          - required
            docker-compose.yml  - optional (overrides Dockerfile if present)
            metadata.json       - optional {description, tags, created_at}
    """
    name: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    has_compose: bool = False
    valid: bool = False
    validation_errors: list[str] = field(default_factory=list)
    created_at: str = ""


def _discover_configs() -> list[DockerDeployConfig]:
    """Scan docker_config_dir() for available deployment configs."""
    configs: list[DockerDeployConfig] = []
    root = docker_config_dir()
    if not root.is_dir():
        return configs
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        df = entry / "Dockerfile"
        meta = entry / "metadata.json"
        compose = entry / "docker-compose.yml"
        cfg = DockerDeployConfig(name=entry.name)
        cfg.has_compose = compose.exists()
        cfg.valid = df.exists() or compose.exists()
        if not cfg.valid:
            cfg.validation_errors.append("Neither Dockerfile nor docker-compose.yml found")
        if meta.exists():
            try:
                import json as _json
                md = _json.loads(meta.read_text())
                cfg.description = md.get("description", "")
                cfg.tags = md.get("tags", [])
                cfg.created_at = md.get("created_at", "")
            except Exception:
                pass
        configs.append(cfg)
    return configs


def check_docker_available() -> dict:
    """Check if Docker is installed and responding.

    Returns dict with keys:
      - installed: bool
      - version: str (empty if not installed)
      - running: bool (whether the daemon is reachable)
      - error: str (if anything went wrong)
    """
    result = {"installed": False, "version": "", "running": False, "error": ""}
    try:
        raw = subprocess.run(
            ["docker", "--version"],
            capture_output=True, timeout=10,
        )
        if raw.returncode == 0:
            result["installed"] = True
            result["version"] = raw.stdout.decode().strip()
        else:
            result["error"] = raw.stderr.decode().strip()
            return result
    except FileNotFoundError:
        result["error"] = "docker command not found on PATH"
        return result
    except Exception as e:
        result["error"] = str(e)
        return result

    # Check daemon is reachable
    try:
        ping = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True, timeout=10,
        )
        if ping.returncode == 0:
            result["running"] = True
        else:
            result["running"] = False
            result["error"] = ping.stderr.decode().strip()
    except Exception as e:
        result["running"] = False
        result["error"] = str(e)

    return result


def validate_dockerfile(path: Path) -> tuple[bool, list[str]]:
    """Validate a Dockerfile by running docker build --check (if available)
    or falling back to a basic syntax parse.

    Returns (valid, errors_list).
    """
    if not path.exists():
        return False, ["File not found"]
    if not path.is_file():
        return False, ["Not a regular file"]

    errors: list[str] = []
    # Try the modern --check flag (BuildKit)
    try:
        check = subprocess.run(
            ["docker", "build", "--check", str(path.parent)],
            capture_output=True, timeout=60,
        )
        if check.returncode == 0:
            return True, []
        stderr = check.stderr.decode().strip()
        if stderr:
            errors.append(stderr)
        return False, errors
    except FileNotFoundError:
        errors.append("docker not available")
        return False, errors
    except Exception as e:
        errors.append(str(e))
        return False, errors


def validate_compose(path: Path) -> tuple[bool, list[str]]:
    """Validate a docker-compose.yml by running docker compose config."""
    if not path.exists():
        return False, ["File not found"]
    errors: list[str] = []
    try:
        check = subprocess.run(
            ["docker", "compose", "config", "--quiet", "-f", str(path)],
            capture_output=True, timeout=30,
        )
        if check.returncode == 0:
            return True, []
        stderr = check.stderr.decode().strip()
        if stderr:
            errors.append(stderr)
        return False, errors
    except FileNotFoundError:
        errors.append("docker not available")
        return False, errors
    except Exception as e:
        errors.append(str(e))
        return False, errors


def save_config(name: str, dockerfile_content: str,
                 compose_content: str = "",
                 description: str = "",
                 tags: list[str] | None = None) -> DockerDeployConfig:
    """Save a new Docker deployment config.

    Creates a subdirectory under docker_config_dir() and writes the files.
    """
    config_dir = docker_config_dir() / name
    config_dir.mkdir(parents=True, exist_ok=True)

    # Write Dockerfile
    (config_dir / "Dockerfile").write_text(dockerfile_content)

    # Write compose if provided
    compose_path = config_dir / "docker-compose.yml"
    if compose_content:
        compose_path.write_text(compose_content)
    elif compose_path.exists():
        compose_path.unlink()

    # Write metadata
    import json as _json
    from datetime import datetime
    meta = {
        "description": description,
        "tags": tags or [],
        "created_at": datetime.utcnow().isoformat(),
    }
    (config_dir / "metadata.json").write_text(_json.dumps(meta, indent=2))

    # Validate
    cfg = DockerDeployConfig(name=name, description=description,
                              tags=tags or [])
    cfg.has_compose = bool(compose_content)
    if cfg.has_compose:
        valid, errs = validate_compose(config_dir / "docker-compose.yml")
        cfg.valid = valid
        cfg.validation_errors = errs
    else:
        valid, errs = validate_dockerfile(config_dir / "Dockerfile")
        cfg.valid = valid
        cfg.validation_errors = errs
    cfg.created_at = meta["created_at"]
    return cfg


def get_config_path(name: str) -> Path | None:
    """Return the path to a saved config, or None if not found."""
    d = docker_config_dir() / name
    if not d.is_dir():
        return None
    df = d / "Dockerfile"
    compose = d / "docker-compose.yml"
    if compose.exists():
        return compose
    if df.exists():
        return df
    return None


# ── Defaults ──────────────────────────────────────────────────────────
DEFAULT_IMAGE = "seren-live-stores"
DEFAULT_CONTAINER_NAME = "seren-probe-target"

# NOT 7420-7424. Those are the OPERATOR'S REAL STORES (memory / loci-v / loci-nv /
# scc-nv / scc-v), and start_container() publishes these straight to the host:
#
#     port_args = ["-p", f"{memory_port}:{memory_port}", ...]   ->  -p 7420:7420
#
# So a test container spun up on the defaults either COLLIDES with the live
# SerenMemory, or -- if the real one happens to be down -- silently BECOMES the
# thing listening on 7420. Anything reaching for "my memory" then gets a container
# full of synthetic corpus instead. That is not a data bug, it is an IMPERSONATION
# bug, and it is worse: nothing is corrupted, everything is just quietly wrong.
#
# 752x keeps the same readable 1:1 mapping (memory / loci-v / loci-nv / scc-nv /
# scc-v) far away from anything real. tests/test_layering.py forbids 7420-7424
# anywhere in this package's executable code -- do not put them back.
DEFAULT_MEMORY_PORT = 7520
DEFAULT_LOCI_V_PORT = 7521
DEFAULT_LOCI_NV_PORT = 7522
DEFAULT_SCC_NV_PORT = 7523
DEFAULT_SCC_V_PORT = 7524

# How long to wait for all services to respond before giving up.
# Generous ON PURPOSE: a 'vector' Loci downloads a sentence-transformers model
# from HuggingFace on FIRST boot before it binds a socket, which can easily take
# minutes on a cold cache or a busy box. 60s was too tight and produced the most
# misleading failure we've had - a container answering /health in 0ms while the
# harness insisted it never came up. A slow first boot is not a broken service.
# (Compose's own healthcheck gets a matching start_period; see topology_emit.)
HEALTH_CHECK_TIMEOUT = 300.0


# ── topology state persistence (survive an app restart) ──────────────────
# The running pod lives in DOCKER; the app's KNOWLEDGE of it lived only in
# app.state - so restarting SerenProbe orphaned a perfectly good fleet and the
# operator had to rebuild + reseed (an hour, on a big corpus) for nothing.
# Persist the pod's identity so a restarted app can ADOPT what's already up.
# Lives at state_file() -- <state_dir>/topology_state.json.


def save_topology_state(state: dict) -> None:
    """Write the running pod's identity to disk. Best-effort: never break a
    working spin-up just because we couldn't write a convenience file."""
    import json
    path = state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as exc:                                   # noqa: BLE001
        logger.warning("could not persist topology state: %s", exc)


def load_topology_state() -> dict | None:
    import json
    path = state_file()
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:                     # noqa: BLE001
        logger.warning("could not read topology state: %s", exc)
    return None


def clear_topology_state() -> None:
    try:
        state_file().unlink(missing_ok=True)
    except OSError:
        pass
    # Results describe a pod. Tear the pod down and they stop describing anything --
    # dropped HERE rather than at each call site so "stop" can never forget and leave
    # a dead fleet's numbers looking current. Captures the same, doubly so: a capture
    # is member-store DATA, and it dies with the containers that held it.
    clear_eval_results()
    clear_corpus_captures()


# ── eval RESULTS persistence ───────────────────────────────────────
# Same problem as topology state, one level up, and it went unnoticed longer because
# the failure LOOKS like a fact rather than a gap.
#
# `seeded` survives a restart; the eval results did not -- they lived only in
# app.state.eval_results. So after an adopt (or any app restart) /eval/results
# returned {}, the viewer fell through to renderEvalPlaceholder, and the dashboard
# said "not yet seeded/evaluated" about a pod that had been fully scored an hour
# earlier. The app did not know, and said something definite anyway.
#
# That is the same class of bug as grading against a missing answer key: "no data"
# and "a measured zero" are different claims, and a dashboard that renders them
# identically will send you to re-run an hour of work you already have. It also now
# bites harder, because the regrade plan tells you a sweep is available while the
# table above it implies nothing has ever been evaluated.
#
# KEYED BY PROJECT NAME on purpose: results belong to the pod that produced them.
# Adopt a different project and these must NOT surface -- stale numbers attributed
# to the wrong fleet are worse than no numbers.
# Lives at results_file() -- <state_dir>/eval_results.json.


def save_eval_results(project_name: str, results: dict, fingerprint: str = "",
                      seeded_at: str = "", question_hash: str = "") -> None:
    """Persist a completed eval's results next to the topology state. Best-effort:
    never fail a finished eval because a convenience file could not be written --
    the numbers are already in the response either way.

    THREE FACTS, because results go stale three independent ways and each one has to
    be checkable on its own:
      fingerprint   - the FLEET this described (structure_signature hash). project_name
                      alone is worthless here: it is the same string for every pod
                      ever started.
      seeded_at     - the DATA. Scored before the last reseed => scored against
                      content that no longer exists.
      question_hash - the QUESTIONS. Edit the question set and the old numbers answer
                      a set nobody is asking any more.
    All three must still hold for a restore to mean anything.
    """
    import json
    from datetime import datetime
    path = results_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"project_name": project_name,
             "fingerprint": fingerprint,
             "seeded_at": seeded_at,
             "question_hash": question_hash,
             "saved_at": datetime.utcnow().isoformat(),
             "results": results}, indent=2), encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:      # noqa: BLE001
        logger.warning("could not persist eval results: %s", exc)


def eval_results_staleness(env: dict, fingerprint: str = "", seeded_at: str = "",
                           question_hash: str = "") -> str:
    """Why this saved envelope can no longer be trusted, or "" if it still can.

    ONE place decides, for the same reason the capture guard has one: a rule that
    lives in two places is a rule that will eventually disagree with itself, and the
    two disagreeing copies both look right in review.

    Empty inputs mean "unknown, don't judge on this axis" -- an envelope written by
    an older build has no fingerprint, and refusing every one of those would throw
    away good results to enforce a check that did not exist when they were made.
    """
    if fingerprint and env.get("fingerprint") and env["fingerprint"] != fingerprint:
        return ("the topology changed since these were scored - different stores, ports, "
                "wiring or version pins")
    if seeded_at and env.get("saved_at") and env["saved_at"] < seeded_at:
        return "the stores were reseeded after these were scored"
    if question_hash and env.get("question_hash") and env["question_hash"] != question_hash:
        return "the question set changed since these were scored"
    return ""


def load_eval_results(project_name: str | None = None) -> dict | None:
    """The saved envelope {project_name, saved_at, results}, or None.

    Pass project_name to REFUSE results belonging to a different pod. A caller that
    skips the check is asking to attribute one fleet's numbers to another.
    """
    import json
    path = results_file()
    try:
        if not path.exists():
            return None
        env = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:                 # noqa: BLE001
        logger.warning("could not read eval results: %s", exc)
        return None
    if not isinstance(env, dict) or not isinstance(env.get("results"), dict):
        return None
    if project_name is not None and env.get("project_name") != project_name:
        return None
    return env


def clear_eval_results() -> None:
    try:
        results_file().unlink(missing_ok=True)
    except OSError:
        pass


# ── regrade CAPTURE persistence ────────────────────────────────────
# A capture is a frozen snapshot of what every member store returned for every
# corpus question -- the thing capture-replay sweeps against. Persisting it turns
# "capture then sweep" into two separate, honest actions: capture once (the only
# part that touches containers), then regrade all afternoon from disk.
#
# THE DANGER IS STALENESS, and it is the nastiest shape of wrong: a stale capture
# produces a CONFIDENT, fully-populated result table about data that no longer
# exists. Nothing errors. So the envelope carries what the guard needs:
#   - project_name: captures belong to the pod that produced them (same guard as
#     eval results -- another fleet's candidates are worse than none)
#   - question_hash: a capture only answers the queries it recorded; changed
#     questions mean capture misses that grade as retrieval failures
#   - captured_at PER CORPUS: compared against topology_state's seeded_at --
#     ISO-8601 UTC strings, so string comparison is chronological comparison
#
# Size note: All-scc is ~130 questions x 22 stores x capture_n hits of full
# response JSON -- tens of MB. Fine on disk, deliberate on write: this file is
# rewritten whole per capture, not appended.
# Lives at captures_file() -- <state_dir>/corpus_captures.json.


def save_corpus_captures(project_name: str, corpora: dict, question_hash: str) -> None:
    """Merge these corpora's captures into the saved envelope. Same project and
    same question_hash -> existing corpora survive (capturing just Characters must
    not discard Geography's still-valid capture). Different project or different
    question_hash -> the old envelope is REPLACED, because every capture in it is
    already invalid and keeping it around just gives the staleness guard more ways
    to be half-right."""
    import json
    from datetime import datetime
    now = datetime.utcnow().isoformat()
    env = {"project_name": project_name, "question_hash": question_hash, "corpora": {}}
    path = captures_file()
    try:
        if path.exists():
            old = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(old, dict) and old.get("project_name") == project_name
                    and old.get("question_hash") == question_hash):
                env["corpora"] = old.get("corpora", {})
    except (OSError, ValueError):
        pass                                   # unreadable old file: start clean
    for name, cap in corpora.items():
        env["corpora"][name] = {"captured_at": now, "capture": cap}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(env), encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:    # noqa: BLE001
        logger.warning("could not persist corpus captures: %s", exc)


def load_corpus_captures(project_name: str | None = None) -> dict | None:
    """The saved envelope {project_name, question_hash, corpora}, or None. Pass
    project_name to refuse another pod's captures."""
    import json
    path = captures_file()
    try:
        if not path.exists():
            return None
        env = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:               # noqa: BLE001
        logger.warning("could not read corpus captures: %s", exc)
        return None
    if not isinstance(env, dict) or not isinstance(env.get("corpora"), dict):
        return None
    if project_name is not None and env.get("project_name") != project_name:
        return None
    return env


def clear_corpus_captures() -> None:
    try:
        captures_file().unlink(missing_ok=True)
    except OSError:
        pass


def adoptable_topology() -> dict | None:
    """Is there a pod already running that this app could ADOPT instead of rebuild?

    Returns the saved state enriched with a live `compose ps` reading, or None.
    Adoption is only offered if containers are ACTUALLY up: a stale state file for
    a fleet that's already gone must never tempt anyone into adopting a ghost.
    (Verify, don't assume - the file is a memory, `compose ps` is the truth.)
    """
    st = load_topology_state()
    if not st or not st.get("work_dir") or not st.get("project_name"):
        return None
    ps = compose_ps(st["work_dir"], st["project_name"])
    if not (ps.get("ok") and ps.get("running")):
        return None
    return {**st, "services": ps["services"], "running_count": ps["running"],
            "service_total": ps["total"]}


# Poll interval while waiting for services to become healthy.
HEALTH_CHECK_INTERVAL = 1.0


@dataclass
class DockerEnvState:
    """Snapshot of a running Docker environment - URLs the eval suite hits.

    All five service URLs are set when the container starts.  The NV
    (no-vector) and V (vector) variants are separate so the eval suite
    can compare side-by-side.
    """
    container_id: str = ""
    container_name: str = ""
    image: str = ""
    memory_url: str = ""
    loci_v_url: str = ""   # SerenLoci with vector (7421)
    loci_nv_url: str = ""  # SerenLoci no-vector (7422)
    scc_nv_url: str = ""   # SCC fans memory + loci-nv (7423)
    scc_v_url: str = ""    # SCC fans memory + loci-v  (7424)
    started_at: float = 0.0
    logs: list[str] = field(default_factory=list)


# ── Low-level Docker helpers ──────────────────────────────────────────

def _run_docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run a docker CLI command and return the result. Raises on non-zero exit."""
    cmd = ["docker", *args]
    logger.debug("docker: %s", " ".join(cmd))
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode().strip() or proc.stdout.decode().strip()
        raise RuntimeError(f"docker {' '.join(args[:3])} failed: {err}")
    return proc


def _container_ip(container_id: str) -> str:
    """Get the container's IP address from docker inspect."""
    raw = _run_docker(
        "inspect", container_id,
        "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
    )
    return raw.stdout.decode().strip()


def _find_free_port() -> int:
    """Ask the OS for a free TCP port (used when port mapping collides)."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockport()[1]


# ── Health checks ─────────────────────────────────────────────────────

def _wait_for_service(url: str, label: str, timeout: float) -> str:
    """Poll GET /health until the service responds 200 or timeout expires.

    Returns the final health payload as a string on success; raises on
    timeout.
    """
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=3.0)
            if r.status_code == 200:
                return r.text
        except Exception as e:
            last_err = str(e)
        time.sleep(HEALTH_CHECK_INTERVAL)
    raise TimeoutError(
        f"{label} at {url} did not become healthy in {timeout}s: {last_err}"
    )


def _wait_for_all_healthy(
    memory_url: str,
    loci_v_url: str,
    loci_nv_url: str,
    scc_nv_url: str,
    scc_v_url: str,
    timeout: float = HEALTH_CHECK_TIMEOUT,
) -> None:
    """Block until all five services respond to /health, or raise."""
    logger.info("Waiting for stores to become healthy ...")
    _wait_for_service(memory_url, "SerenMemory", timeout)
    logger.info("  ✓ SerenMemory             at %s", memory_url)
    _wait_for_service(loci_v_url, "SerenLoci-Vector", timeout)
    logger.info("  ✓ SerenLoci-Vector        at %s", loci_v_url)
    _wait_for_service(loci_nv_url, "SerenLoci", timeout)
    logger.info("  ✓ SerenLoci               at %s", loci_nv_url)
    _wait_for_service(scc_nv_url, "SerenCorpusCallosum", timeout)
    logger.info("  ✓ SerenCorpusCallosum     at %s", scc_nv_url)
    _wait_for_service(scc_v_url, "SerenCorpusCallosum-Vector", timeout)
    logger.info("  ✓ SerenCorpusCallosum-Vector at %s", scc_v_url)
    logger.info("All stores healthy.")


# ── Container lifecycle ───────────────────────────────────────────────

def build_image(
    image: str = DEFAULT_IMAGE,
    dockerfile_dir: Optional[str] = None,
    build_args: Optional[dict[str, str]] = None,
) -> str:
    """Build the Docker image.  Returns the image name.

    If *dockerfile_dir* is None, the module looks for ``Dockerfile``
    relative to the package root (``serenprobe/..``).  Pass an explicit
    path to point at a custom Dockerfile location.
    """
    if dockerfile_dir is None:
        # Default: look next to the serenprobe package (repo root).
        dockerfile_dir = str(Path(__file__).resolve().parent.parent)

    cmd = ["build", "-t", image, dockerfile_dir]
    if build_args:
        for k, v in build_args.items():
            cmd += ["--build-arg", f"{k}={v}"]

    _run_docker(*cmd, timeout=300)
    logger.info("Built image %s from %s", image, dockerfile_dir)
    return image


def start_container(
    image: str = DEFAULT_IMAGE,
    container_name: str = DEFAULT_CONTAINER_NAME,
    memory_port: int = DEFAULT_MEMORY_PORT,
    loci_v_port: int = DEFAULT_LOCI_V_PORT,
    loci_nv_port: int = DEFAULT_LOCI_NV_PORT,
    scc_nv_port: int = DEFAULT_SCC_NV_PORT,
    scc_v_port: int = DEFAULT_SCC_V_PORT,
) -> DockerEnvState:
    """Start a container from *image* and map its ports to the host.

    Returns a ``DockerEnvState`` with the container ID and the
    ``http://127.0.0.1:<port>`` URLs for each service.  The container
    is not yet guaranteed healthy - call ``wait_for_healthy()`` or use
    ``DockerEnv`` which does both.
    """
    port_args = [
        "-p", f"{memory_port}:{memory_port}",
        "-p", f"{loci_v_port}:{loci_v_port}",
        "-p", f"{loci_nv_port}:{loci_nv_port}",
        "-p", f"{scc_nv_port}:{scc_nv_port}",
        "-p", f"{scc_v_port}:{scc_v_port}",
    ]

    raw = _run_docker(
        "run", "-d",
        "--name", container_name,
        *port_args,
        image,
    )
    cid = raw.stdout.decode().strip()

    state = DockerEnvState(
        container_id=cid,
        container_name=container_name,
        image=image,
        memory_url=f"http://127.0.0.1:{memory_port}",
        loci_v_url=f"http://127.0.0.1:{loci_v_port}",
        loci_nv_url=f"http://127.0.0.1:{loci_nv_port}",
        scc_nv_url=f"http://127.0.0.1:{scc_nv_port}",
        scc_v_url=f"http://127.0.0.1:{scc_v_port}",
        started_at=time.time(),
    )
    logger.info("Started container %s (%s) from %s", container_name, cid[:12], image)
    return state


def wait_for_healthy(state: DockerEnvState, timeout: float = HEALTH_CHECK_TIMEOUT) -> DockerEnvState:
    """Block until all five services inside *state* respond to /health.

    Populates ``state.logs`` with any startup log lines captured from
    the container.  Returns *state* for chaining.
    """
    _wait_for_all_healthy(
        state.memory_url,
        state.loci_v_url,
        state.loci_nv_url,
        state.scc_nv_url,
        state.scc_v_url,
        timeout=timeout,
    )
    # Grab a few lines of container logs for diagnostics.
    try:
        raw = _run_docker("logs", "--tail", "10", state.container_id)
        state.logs = raw.stdout.decode().strip().splitlines()
    except Exception:
        pass
    return state


def stop_container(state: DockerEnvState, remove: bool = True) -> None:
    """Stop the container and optionally remove it.

    Always best-effort: logs any Docker errors but never raises, so the
    caller can safely call this in a ``finally`` block.
    """
    cid = state.container_id
    if not cid:
        return
    try:
        _run_docker("stop", cid, timeout=30)
        logger.info("Stopped container %s", cid[:12])
    except Exception as e:
        logger.warning("Error stopping container: %s", e)

    if remove:
        try:
            _run_docker("rm", cid, timeout=30)
            logger.info("Removed container %s", cid[:12])
        except Exception as e:
            logger.warning("Error removing container: %s", e)


def container_status(container_name: str = DEFAULT_CONTAINER_NAME) -> dict:
    """Return the status of a container by name, without managing it.

    Useful when the container is started externally (e.g. by a CI job or
    the user's own docker-compose).  Returns a dict with keys:
      - exists: bool
      - running: bool
      - id: str (short)
      - ports: dict or None
      - error: str (if inspect failed)
    """
    result: dict = {"exists": False, "running": False, "id": "", "ports": None}
    try:
        raw = _run_docker(
            "inspect", container_name,
            "--format", "{{.Id}} {{.State.Status}}",
        )
        out = raw.stdout.decode().strip()
        parts = out.split(None, 1)
        if len(parts) == 2:
            result["id"] = parts[0][:12]
            result["exists"] = True
            result["running"] = parts[1] == "running"
        else:
            result["error"] = f"unexpected inspect output: {out}"
            return result

        # Port mappings
        try:
            pr = _run_docker(
                "inspect", container_name,
                "--format", "{{json .NetworkSettings.Ports}}",
            )
            import json as _json
            ports_raw = pr.stdout.decode().strip()
            if ports_raw and ports_raw != "null" and ports_raw != "{}":
                result["ports"] = _json.loads(ports_raw)
        except Exception:
            result["ports"] = None
    except RuntimeError as e:
        result["error"] = str(e)
    return result


# ── Context manager ───────────────────────────────────────────────────

class DockerEnv:
    """Context manager that builds (if needed), starts, and tears down a
    Docker test environment.

    Usage::

        with DockerEnv() as env:
            # env.state has .memory_url, .loci_v_url, .loci_nv_url,
            # .scc_nv_url, .scc_v_url
            results = run_live_evaluation(
                memory_url=env.state.memory_url,
                loci_nv_url=env.state.loci_nv_url,
                loci_v_url=env.state.loci_v_url,
                scc_nv_url=env.state.scc_nv_url,
                scc_v_url=env.state.scc_v_url,
            )

    On exit the container is stopped and removed regardless of errors.
    """

    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        container_name: str = DEFAULT_CONTAINER_NAME,
        memory_port: int = DEFAULT_MEMORY_PORT,
        loci_v_port: int = DEFAULT_LOCI_V_PORT,
        loci_nv_port: int = DEFAULT_LOCI_NV_PORT,
        scc_nv_port: int = DEFAULT_SCC_NV_PORT,
        scc_v_port: int = DEFAULT_SCC_V_PORT,
        auto_build: bool = True,
        build_dir: Optional[str] = None,
        health_timeout: float = HEALTH_CHECK_TIMEOUT,
    ):
        self.image = image
        self.container_name = container_name
        self.memory_port = memory_port
        self.loci_v_port = loci_v_port
        self.loci_nv_port = loci_nv_port
        self.scc_nv_port = scc_nv_port
        self.scc_v_port = scc_v_port
        self.auto_build = auto_build
        self.build_dir = build_dir
        self.health_timeout = health_timeout
        self.state: DockerEnvState | None = None

    def __enter__(self) -> DockerEnvState:
        if self.auto_build:
            build_image(self.image, dockerfile_dir=self.build_dir)

        state = start_container(
            image=self.image,
            container_name=self.container_name,
            memory_port=self.memory_port,
            loci_v_port=self.loci_v_port,
            loci_nv_port=self.loci_nv_port,
            scc_nv_port=self.scc_nv_port,
            scc_v_port=self.scc_v_port,
        )
        wait_for_healthy(state, timeout=self.health_timeout)
        self.state = state
        return state

    def __exit__(self, *exc_info) -> None:
        if self.state is not None:
            stop_container(self.state, remove=True)
            self.state = None


# ── Topology-driven lifecycle (compile → emit → compose up → health-gate) ──
# Supersedes the fixed-5-store single-image path above: the compiler assigns
# every port, the emitter bakes correct-by-construction corpus→store wiring into
# each corpus's yaml, and we `docker compose up` the whole declared
# constellation. The old _find_free_port remap is obsolete under this model -
# ports are declared, not discovered.

@dataclass
class TopologyEnvState:
    """A spun-up topology: the host URLs the eval hits + teardown handles."""
    project_name: str
    work_dir: str
    url_of: dict[str, str]                 # store name -> host URL (127.0.0.1:port)
    loci: list[str] = field(default_factory=list)
    memory: list[str] = field(default_factory=list)
    corpus: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)


def host_url_map(topology) -> dict[str, str]:
    """Every store's HOST-published URL - what the eval (on the host) hits.
    Deterministic from the compiled ports; no container inspection needed.
    (Distinct from the container-DNS URLs baked into the corpus yamls.)"""
    out: dict[str, str] = {}
    for n in topology.loci + topology.memory:
        out[n.name] = f"http://127.0.0.1:{n.port}"
    for c in topology.corpus:
        out[c.name] = f"http://127.0.0.1:{c.port}"
    return out


def topology_work_dir(project_name: str) -> Path:
    """Where a pod's compose file and its nodes' config files are written: under
    this Probe's own state dir, beside its runs and datasets.

    It has to outlive more than an up and a down. The containers bind-mount
    those config files, so the folder must be there for as long as the
    containers are, a reboot included. Until 7 Dec 2026 it was the system temp
    dir, which a reboot empties: the pod's containers kept their seeded data
    and had nothing to mount, and a plain `docker start` then made root-owned
    folders where the files had been, which locked Probe out of writing them
    again. A pod started before the change keeps the folder it was started in
    (the saved state names it), so an upgrade strands nothing."""
    return state_dir() / "pods" / project_name


def write_compose(emitted, work_dir: Path) -> Path:
    """Write the compose + each corpus's seren-corpus-callosum.yaml to disk."""
    work_dir.mkdir(parents=True, exist_ok=True)
    compose_path = work_dir / "docker-compose.yml"
    compose_path.write_text(yaml.safe_dump(emitted.compose, sort_keys=False), encoding="utf-8")
    for fn, doc in emitted.corpus_files.items():
        (work_dir / fn).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    # Copy the shipped basic Dockerfiles in beside the compose so the build
    # context (".") is self-contained. image: overrides that skip build don't
    # need them; copying is harmless either way.
    #
    # parent.parent, NOT parent. This module lives at seren_probe/runtime/docker_env.py
    # and the Dockerfiles at seren_probe/dockerfiles/ -- one level UP from here. When
    # docker_env moved into the runtime layer this path moved with it and started
    # pointing at seren_probe/runtime/dockerfiles, which does not exist.
    #
    # And the `if is_dir()` guard made that SILENT: nothing copied, no error, and the
    # build quietly reused whatever stale Dockerfiles were left in the temp work_dir
    # from a spin-up predating the move. Edits to the shipped Dockerfiles simply never
    # reached the build -- for however long it has been broken -- and the only symptom
    # was images that didn't have the change in them.
    #
    # So the guard is gone too. If the Dockerfiles are missing from an INSTALLED
    # package that is a packaging bug, and it should say so here rather than hand
    # BuildKit a context full of last month's files. (image_overrides skip the build
    # entirely, so a missing-context error only fires when the files are genuinely
    # needed -- see below.)
    import shutil
    dockerfiles = Path(__file__).parent.parent / "dockerfiles"
    copied = 0
    if dockerfiles.is_dir():
        for df in dockerfiles.glob("*.Dockerfile"):
            shutil.copy2(df, work_dir / df.name)
            copied += 1
    if not copied:
        # Loud, but not fatal: a topology built entirely from image_overrides never
        # reads these. Compose will fail with a clear "dockerfile not found" if they
        # were actually required, and this line explains why they are absent.
        logger.warning(
            "no Dockerfiles copied into the build context from %s - a build (rather "
            "than an image: override) will fail. This is a packaging/path bug, not a "
            "config one.", dockerfiles)
    return compose_path


def _run_docker_streamed(*args: str, timeout: int = 600, env: dict | None = None) -> list[str]:
    """Run a docker CLI command and STREAM its output to the log as it happens.

    _run_docker captures everything and hands it back only on completion. For a
    `compose up --build` that pulls torch twice, that is TEN MINUTES OF TOTAL
    SILENCE followed by a wall of text -- and a build with no progress output is
    indistinguishable from a hang. That ambiguity is not a cosmetic problem: it is
    the difference between "wait, it's working" and "this is broken, kill it."
    A long operation must narrate itself. Stream it.

    The timeout is enforced by a watchdog thread rather than the read loop, because
    a build that hangs producing NO output would never reach a deadline check that
    only runs per-line -- the exact case the timeout exists to catch.

    `env` is laid over this process's environment for the docker process alone:
    how a pod's keys reach compose's ${SEREN_PROBE_KEY_*} interpolations without
    touching the file, the command line or this process's own environment.
    """
    cmd = ["docker", *args]
    logger.info("docker: %s", " ".join(cmd))
    # BUILDKIT_PROGRESS=plain: BuildKit's default 'auto' renderer draws a fancy
    # TTY progress widget, and when it detects it is NOT on a terminal (which is
    # exactly our case -- we're piping it) it can go nearly silent. Plain mode emits
    # one readable line per step, which is the entire point of streaming this.
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,   # BuildKit writes progress to stderr; fold it in
        text=True,
        errors="replace",
        bufsize=1,
        env={**os.environ, "BUILDKIT_PROGRESS": "plain", **(env or {})},
    )
    timed_out: list[bool] = []

    def _kill():
        timed_out.append(True)
        proc.kill()

    watchdog = threading.Timer(timeout, _kill)
    watchdog.start()
    lines: list[str] = []
    try:
        for raw in proc.stdout:                     # type: ignore[union-attr]
            line = raw.rstrip()
            if line:
                lines.append(line)
                logger.info("  | %s", line)
    finally:
        watchdog.cancel()
        if proc.stdout:
            proc.stdout.close()
        rc = proc.wait()

    if timed_out:
        raise TimeoutError(f"docker {' '.join(args[:3])} exceeded {timeout}s and was killed")
    if rc != 0:
        tail = "\n".join(lines[-20:]) or "(no output)"
        raise RuntimeError(f"docker {' '.join(args[:3])} failed (exit {rc}):\n{tail}")
    return lines


def compose_up(work_dir: Path, project_name: str, build: bool = True, env: dict | None = None) -> None:
    """Bring the topology up under its project name, REPLACING whatever pod held
    that name before.

    --remove-orphans, because every pod shares one project name and one work
    dir. Without it (until 22 Oct 2026) a second ProbeConfig started over a
    running first one created its own services and left the first one's running
    as orphans of the same project: a 'before' pod stayed up beside
    'after', Stop (which reads the current compose file) took only 'after' down,
    and five 'before' containers ran for twelve hours where nothing in the Probe
    could see or stop them, while compose ps counted them as this pod running.
    """
    args = ["compose", "-p", project_name, "-f", str(work_dir / "docker-compose.yml"), "up", "-d",
            "--remove-orphans"]
    if build:
        args.append("--build")
    # Streamed, not captured: this is the ten-minute one. The operator watching the
    # probe log should see layers pulling, not a blinking cursor. `env` carries the
    # pod's keys for compose to interpolate (spin_up_topology builds it).
    _run_docker_streamed(*args, timeout=1800, env=env)


def compose_down(work_dir, project_name: str) -> None:
    """Best-effort teardown; never raises (safe in a finally / shutdown).

    NO -v. That flag removes the compose file's NAMED volumes, and the only named
    volume in an emitted topology is seren-probe-model-cache -- the shared
    HuggingFace / sentence-transformers / chroma-ONNX cache every model-loading
    store mounts.

    With -v, that cache survived exactly one pod lifetime: every teardown deleted it,
    so every spin-up was a COLD start again, and a cold start means every vector Loci
    and every Memory races for the same model at once against a per-IP rate limit.
    That is fine at five stores and fatal at thirty-six -- containers stuck at
    "Waiting for application startup" until compose declares them unhealthy and tears
    down every corpus depending on them. The volume existed precisely to stop that and
    was being destroyed on the one boundary it was meant to cross.

    Store DATA is not at risk here: it lives inside the containers, which `down`
    removes regardless. The cache holds downloaded MODEL WEIGHTS -- identical bytes
    for every topology, nothing corpus-specific, nothing that can go stale in a way
    that affects a score. Keeping it is free; re-fetching it is not.

    To reclaim the space deliberately:  docker volume rm seren-probe-model-cache

    --remove-orphans: Stop takes down every container under the project name,
    not only the services in the current compose file (see compose_up).
    """
    try:
        _run_docker("compose", "-p", project_name,
                    "-f", str(Path(work_dir) / "docker-compose.yml"), "down", "--remove-orphans", timeout=120)
    except Exception as e:
        logger.warning("compose down: %s", e)


class SpinUpError(RuntimeError):
    """A spin-up that got as far as a pod and no further. The pod has been
    taken down; `logs` is the tail of what its containers said."""

    def __init__(self, message: str, logs: list[str] | None = None):
        super().__init__(message)
        self.logs = logs or []


def compose_logs(work_dir, project_name: str, tail: int = 20) -> list[str]:
    """The last `tail` lines the pod's containers wrote; [] when docker will
    not say. Never raises."""
    try:
        raw = _run_docker("compose", "-p", project_name,
                          "-f", str(Path(work_dir) / "docker-compose.yml"), "logs", "--tail", str(tail), timeout=30)
        return raw.stdout.decode(errors="replace").strip().splitlines()[-tail:]
    except Exception:
        return []


def find_pod_containers(project_name: str) -> list[dict]:
    """Every container docker holds under a compose project name, running or
    not, as [{name, state}] - found by the label compose stamps on them, so a
    pod this process has no record of (a spin-up that failed before the
    state was kept, a Probe that restarted) is still found. [] when docker
    will not say. Never raises."""
    try:
        raw = _run_docker("ps", "-a", "--filter", f"label=com.docker.compose.project={project_name}",
                          "--format", "{{.Names}}\t{{.State}}", timeout=30)
    except Exception as e:
        logger.warning("docker ps for %s: %s", project_name, e)
        return []
    out = []
    for line in raw.stdout.decode(errors="replace").splitlines():
        name, _, state = line.strip().partition("\t")
        if name:
            out.append({"name": name, "state": state or "?"})
    return out


def compose_down_project(project_name: str) -> None:
    """Take down everything under a compose project NAME, with no compose
    file: compose finds the containers by their project label. For a pod
    whose work dir is gone or was never recorded. Never raises."""
    try:
        _run_docker("compose", "-p", project_name, "down", "--remove-orphans", timeout=300)
    except Exception as e:
        logger.warning("compose down %s (by name): %s", project_name, e)


def compose_ps(work_dir, project_name: str) -> dict:
    """Best-effort liveness for the project's compose services. Returns
    {ok, running, total, services:[{name,state}]}. NEVER raises - on any docker
    error returns ok=False so the caller falls back to 'we started it' rather
    than flashing a false 'stopped'. Handles both `docker compose ps --format
    json` shapes: a JSON array, or NDJSON (one object per line), by compose ver."""
    try:
        raw = _run_docker("compose", "-p", project_name,
                          "-f", str(Path(work_dir) / "docker-compose.yml"),
                          "ps", "--format", "json", timeout=30)
        out = raw.stdout.decode(errors="replace").strip()
    except Exception as e:
        logger.warning("compose ps: %s", e)
        return {"ok": False, "running": 0, "total": 0, "services": []}
    import json as _json
    rows: list = []
    try:
        rows = _json.loads(out) if out.startswith("[") else [
            _json.loads(l) for l in out.splitlines() if l.strip()]
    except Exception:
        rows = []
    services = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = r.get("Service") or r.get("Name") or "?"
        state = str(r.get("State") or r.get("Status") or "").lower()
        services.append({"name": name, "state": state})
    running = sum(1 for s in services
                  if any(t in s["state"] for t in ("run", "up", "healthy")))
    return {"ok": True, "running": running, "total": len(services), "services": services}


def wait_for_topology_healthy(url_of: dict[str, str], timeout: float = HEALTH_CHECK_TIMEOUT) -> None:
    """Health-gate EVERY store (N, not hardcoded 5) on its host port."""
    for name, url in url_of.items():
        _wait_for_service(url, name, timeout)


def spin_up_topology(topology, project_name: str = DEFAULT_CONTAINER_NAME,
                     build: bool = True, health_timeout: float = HEALTH_CHECK_TIMEOUT,
                     image_overrides: dict | None = None, config=None) -> "TopologyEnvState":
    """emit -> keys -> write -> compose up -> health-gate -> state. `topology` is an
    already-compiled CompiledTopology (compile at the route so errors surface to
    the operator before Docker ever runs). image_overrides (node-name or kind ->
    prebuilt image) skips the build for those services (bring-your-own).

    Keys a node asks for (its Keys:) are resolved from the keys Probe holds
    (`config` names the yaml's) BEFORE anything is written or started: one that
    isn't held refuses the spin-up by name (keys.KeysError), with no pod to tear
    down. The values go to the `up` process's environment and nowhere else."""
    from ..core.topology_emit import emit_compose
    from .keys import env_for
    emitted = emit_compose(topology, image_overrides=image_overrides)
    key_refs = getattr(emitted, "key_refs", None) or {}
    key_env = env_for(key_refs, config) if key_refs else {}
    work_dir = topology_work_dir(project_name)
    write_compose(emitted, work_dir)
    # A pod that asks for no key is brought up exactly as before: no env is passed at all.
    compose_up(work_dir, project_name, build=build, **({"env": key_env} if key_env else {}))
    url_of = host_url_map(topology)
    try:
        wait_for_topology_healthy(url_of, timeout=health_timeout)
    except Exception as gate:
        # The pod is up and a store never answered. Until 28 Oct 2026 this
        # raised straight through: the route answered 500 before any state
        # was kept, so nothing knew the containers existed, /docker/stop said
        # 'Nothing running', and four containers held their ports until
        # someone found them by their compose label (19 Oct). Now the logs
        # are taken, the pod is taken down, and the error says both.
        logs = compose_logs(work_dir, project_name, tail=40)
        compose_down(work_dir, project_name)
        raise SpinUpError(f"{gate}; the pod '{project_name}' was taken down again", logs=logs) from gate
    logs = compose_logs(work_dir, project_name, tail=20)
    return TopologyEnvState(project_name=project_name, work_dir=str(work_dir), url_of=url_of,
                            loci=[n.name for n in topology.loci],
                            memory=[n.name for n in topology.memory],
                            corpus=[c.name for c in topology.corpus], logs=logs)
