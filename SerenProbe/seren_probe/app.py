"""
seren_probe.app
════════════════════════════════════════════════════════════════════════

The FastAPI application for the SerenProbe RAG evaluation suite. Wires the
operator dashboard with endpoints for running evaluations and live configuration.

ENDPOINTS:
    GET  /                     - service info + version  + update status
    GET  /health               - liveness
    GET  /viewer               - the SerenProbe operator dashboard
    GET  /eval/results         - latest full eval results
    POST /eval/run             - run full evaluation against live stores
    GET  /eval/config          - current viewer config
    POST /eval/config          - update viewer configuration
    POST /docker/start         - build + start Docker test environment
    POST /docker/stop          - stop + remove Docker environment
    GET  /docker/status        - current Docker environment status
    POST /docker/run-eval      - one-shot: spin up, eval, tear down
    GET  /docker/config        - list deployment configs + Docker availability
    POST /docker/config/save   - save a new Dockerfile/compose config
    POST /docker/config/activate - set the active deployment config
    POST /docker/validate      - validate Docker install + config syntax
    MCP  /mcp                  - MCP tools (when [mcp] extras installed)

Deliberately parallel to SerenLoci / SerenMemory: same auth posture, same
conditional-MCP-mount shape, same public-paths set.
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager, AsyncExitStack
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from .config import SerenProbeConfig, load_config
from .routes import eval as eval_routes
from .routes import config as config_routes
from .routes import docker as docker_routes
from .routes import oven as bake_routes               # the /bake routes, named for the oven (runtime/bake.py and bakes.py hold the stems)
from .routes import inquisition as bundle_routes   # the .iqz routes, named for the bundle (runtime/bundles.py holds the stem)
from .routes import locksmith as key_routes        # the /keys routes, named for the locksmith (runtime/keys.py holds the stem)

from seren_meninges import get_version
from seren_meninges.updates import updates_payload
from seren_meninges.auth import bearer_auth_middleware
from seren_meninges.viewer import render_from_dir
from seren_sinew.request_log import RequestLoggingMiddleware

from . import __version__ as _fallback_version
APP_VERSION = get_version("seren-probe", fallback=_fallback_version)
log = logging.getLogger(__name__)


def create_app(config: SerenProbeConfig | None = None) -> FastAPI:
    cfg = config or load_config()
    bearer = cfg.server.resolve_bearer()
    # Point the state files (topology state, eval results, corpus captures, docker
    # configs) at storage.state_dir BEFORE anything can read them - the adopt
    # check on the first /docker/status must look in this install's dir, not
    # another cluster's. Set on every create_app so an empty value resets to the
    # default instead of inheriting a previous app's dir.
    from .runtime.docker_env import configure_state_dir, state_dir
    configure_state_dir(cfg.storage.state_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # -- Startup --
        app.state.config = cfg
        app.state.eval_results = {}
        app.state.docker_state = {}
        app.state.docker_config_active = "default"
        app.state.docker_config_path = None
        # The active ProbeConfig, when it came out of an inquisition bundle,
        # survives a restart: the bundle is on disk, so the choice is re-read.
        # (An uploaded text lives only in this process, as it always has, until
        # a pod is started on it and the topology state carries it.)
        app.state.probe_config_text = None
        app.state.probe_config_source = None
        try:
            from .runtime.docker_env import load_active_config
            from .runtime import bundles as _bundles
            choice = load_active_config()
            found = _bundles.config_text(choice["bundle"], str(choice.get("config_name") or "")) if choice else None
            if found:
                edited = bool(choice.get("edited")) and bool(choice.get("text"))
                app.state.probe_config_text = choice["text"] if edited else found[0]
                app.state.probe_config_source = {"bundle": choice["bundle"], "config_name": choice.get("config_name"),
                                                 "base_dir": str(_bundles.bundle_dir(choice["bundle"])),
                                                 "edited": edited}
                log.info(f"[seren-probe] active config: {choice.get('config_name')} from bundle {choice['bundle']}")
            elif choice:
                log.warning(f"[seren-probe] the active config named bundle {choice['bundle']!r}, which is not installed; "
                            f"starting with none")
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[seren-probe] could not re-read the active config: {exc!r}")
        app.state.store_config = {
            "memory_url": cfg.stores.memory_url,
            "loci_nv_url": cfg.stores.loci_nv_url,
            "loci_v_url": cfg.stores.loci_v_url,
            "scc_nv_url": cfg.stores.scc_nv_url,
            "scc_v_url": cfg.stores.scc_v_url,
            "capture_path": cfg.stores.capture_path,
        }
        log.info(f"[seren-probe] viewer ready on {cfg.server.host}:{cfg.server.port}")
        log.info(f"[seren-probe] stores: memory={cfg.stores.memory_url} "
              f"loci-nv={cfg.stores.loci_nv_url} loci-v={cfg.stores.loci_v_url} "
              f"scc-nv={cfg.stores.scc_nv_url} scc-v={cfg.stores.scc_v_url}")
        log.info(f"[seren-probe] state dir: {state_dir()}")

        # -- Optional MCP server --
        try:
            from .mcp.server import mount_mcp_routes
            mcp_server = mount_mcp_routes(app)
        except ImportError as exc:
            mcp_server = None
            log.warning(f"[seren-probe] MCP surface not available; HTTP-only mode ({exc})")
        except Exception as exc:  # noqa: BLE001
            mcp_server = None
            log.warning(f"[seren-probe] MCP mount failed: {exc!r} - continuing without MCP")

        # Enter the MCP session manager's task group if mounted.
        async with AsyncExitStack() as _mcp_stack:
            session_manager = getattr(mcp_server, "session_manager", None)
            if session_manager is not None:
                await _mcp_stack.enter_async_context(session_manager.run())
                log.info("[seren-probe] MCP session manager running")
            yield

        # -- Shutdown: tear down any running Docker container --
        docker_state = app.state.docker_state
        if docker_state and docker_state.get("container_id"):
            try:
                from .runtime.docker_env import stop_container as _stop
                _stop(docker_state)
            except Exception as e:
                log.warning("Docker teardown on shutdown: %s", e)

        print("[seren-probe] shut down")

    app = FastAPI(
        title="SerenProbe",
        description="RAG evaluation toolkit for Seren's memory architecture.",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    # -- Bearer auth --
    app.add_middleware(bearer_auth_middleware(bearer))

    # -- Request logging --
    app.add_middleware(
        RequestLoggingMiddleware,
        service_name="seren-probe",
        env_prefix="SEREN_PROBE",
    )

    # ── Update checker ───────────────────────────────────────
    # "is there a newer seren-workbench". Cosmetic: it polls on a TTL,
    # never in the request path, and every failure mode is a status string
    # rather than an exception.
    #
    # The try/except guards the IMPORT, because a Meninges older than 2.0.0
    # has no updates module. The gate is DELIBERATELY VISIBLE - state stays
    # None and GET / reports status="unavailable" with a reason. A silent
    # fallback would render as "you're up to date", which is the exact
    # failure shape that let mcp 2.0.0 quietly delete this service's /mcp
    # endpoint without anything going red.
    try:
        from seren_meninges.updates import UpdateChecker
        app.state.updates = UpdateChecker(
            "seren-probe",
            enabled=cfg.updates.enabled,
            index_url=cfg.updates.index_url,
            ttl_seconds=cfg.updates.check_interval_hours * 3600.0,
            allow_prerelease=cfg.updates.allow_prerelease,
            fallback_version=APP_VERSION,
        )
    # Catch EVERYTHING, not just ImportError. This whole feature is cosmetic -
    # seren_meninges/version.py states the contract: a version read must never
    # crash startup. A too-narrow catch here already bit us: cfg.updates was
    # missing, the AttributeError sailed past `except ImportError`, and five
    # services failed to boot on a feature that only draws a badge.
    except Exception as exc:
        app.state.updates = None
        log.warning("update checking unavailable (%s)", exc)

    viewer_dir = Path(__file__).resolve().parent / "viewer" / "ui"

    # -- Info routes --
    @app.get("/")
    async def root(request: Request):
        from .runtime.eval_run import configured_store_count
        ts = getattr(request.app.state, "topology_state", None) or {}
        return {
            "service": "SerenProbe",
            "version": APP_VERSION,
            # Live-store URLs the operator typed (normally none) and whether a
            # pod SerenProbe started is up. This was a literal 5 for a long
            # time, a leftover from the fixed-five design.
            "stores": configured_store_count(getattr(request.app.state, "store_config", None)),
            "topology_running": bool(ts and getattr(request.app.state, "compiled_topology", None)),
            "updates": await updates_payload(
                getattr(request.app.state, "updates", None),
                distribution="seren-probe", installed=APP_VERSION),
        }

    @app.get("/health")
    async def health():
        return {"ok": True, "ts": time.time(), "version": APP_VERSION}

    # -- The operator dashboard viewer --
    @app.get("/viewer")
    async def viewer():
        html = render_from_dir(
            viewer_dir,
            title="SerenProbe",
            brand="Seren<b>Probe</b> · RAG Evaluation Suite",
            subtitle=f"v{APP_VERSION} · probe retrieval quality",
            accent="#8fffb4",
        )
        return HTMLResponse(html)

    # -- Route subpackage mounts --
    app.include_router(eval_routes.router)
    app.include_router(config_routes.router)
    app.include_router(docker_routes.router)
    app.include_router(bake_routes.router)
    app.include_router(bundle_routes.router)
    app.include_router(key_routes.router)

    return app
