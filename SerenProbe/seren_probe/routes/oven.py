"""
The /bake routes: what the active config asks to have grown, and growing it.
Named for the oven, because runtime/ already holds bake.py (the growing) and
bakes.py (the keeping), and a route file never shares a runtime module's name.

A `Bake:` block on a Memory node asks for a long-term grown once by a real
hippocampus and kept (runtime/bakes.py). GET /bake says which bakes the config
asks for and which Probe keeps; POST /bake/run grows the ones it does not.

A bake is grown in a pod of one, under the pod's own name, so it wants the
pod's place: /bake/run is refused while a pod is up, and /docker/start is
refused while a bake is being grown.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bake", tags=["bake"])


def _active_topology(request: Request):
    """The topology the ACTIVE config compiles to (what Start would bring up),
    or the running pod's when no config text is held."""
    from ..core.topology import TopologyError, load_probe_config
    text = getattr(request.app.state, "probe_config_text", None)
    if text is None:
        topo = getattr(request.app.state, "compiled_topology", None)
        if topo is None:
            raise HTTPException(status_code=400, detail="no ProbeConfig is active: activate one (or a bundle's) first.")
        return topo
    source = getattr(request.app.state, "probe_config_source", None) or {}
    try:
        return load_probe_config(text, base_dir=source.get("base_dir"))
    except TopologyError as e:
        raise HTTPException(status_code=400, detail={"stage": "compile", "errors": e.errors, "warnings": e.warnings})


@router.get("")
async def bake_status(request: Request):
    """Every bake the active config asks for: the nodes that ask, its days,
    episodes and model, and whether Probe keeps it (with what it holds, when
    it does). `running` is the bake being grown now, with its last lines."""
    from ..runtime import bakes
    topo = _active_topology(request)
    try:
        rows = await run_in_threadpool(bakes.status, topo)
    except bakes.BakeRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"bakes": rows, "running": getattr(request.app.state, "bake_running", None)}


@router.post("/run")
async def bake_run(request: Request):
    """Grow the bakes the active config asks for that Probe does not keep.
    Body: {again: true} grows every one afresh and replaces what is kept;
    {node: "name"} only the bake that node asks for. Blocks until they are
    kept (a model-made bake is minutes to hours); the log has each day."""
    from ..runtime import bakes
    from ..runtime import keys as _keys
    from ..runtime.docker_env import DEFAULT_CONTAINER_NAME, find_pod_containers
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    topo = _active_topology(request)

    if getattr(request.app.state, "bake_running", None):
        raise HTTPException(status_code=409, detail="a bake is already being grown: GET /bake shows how far along it is.")
    up = bool(getattr(request.app.state, "topology_state", None))
    if not up:
        try:
            up = bool(await run_in_threadpool(find_pod_containers, DEFAULT_CONTAINER_NAME))
        except Exception as exc:        # noqa: BLE001 - no docker to ask is the spin-up's to report
            logger.warning("could not ask docker whether a pod is up before a bake: %s", exc)
    if up:
        raise HTTPException(status_code=409, detail=(
            "a pod is up, and a bake is grown in the pod's place: stop the pod (POST /docker/stop), "
            "run the bake, and start the pod again."))

    cfg = getattr(request.app.state, "config", None)
    running = {"started_at": time.time(), "lines": []}
    request.app.state.bake_running = running

    def say(line: str) -> None:
        logger.info("bake: %s", line)
        running["lines"] = (running["lines"] + [line])[-40:]

    try:
        out = await run_in_threadpool(
            lambda: bakes.grow_declared(topo, again=bool(body.get("again")), only=body.get("node"),
                                        key_of=lambda name: _keys.resolve(name, cfg), config=cfg, log=say))
    except bakes.BakeRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except _keys.KeysError as exc:
        raise HTTPException(status_code=exc.status, detail={"stage": "keys", "error": str(exc)})
    except Exception as exc:            # noqa: BLE001 - the baking pod is already down (bakes.baking_pod)
        logger.error("bake failed: %s", exc)
        raise HTTPException(status_code=500, detail={"stage": "bake", "error": str(exc),
                                                     "logs": list(getattr(exc, "logs", None) or [])})
    finally:
        request.app.state.bake_running = None
    return {"ok": True, "bakes": out}
