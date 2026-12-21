"""Valid HA fixtures for the maintenance tests: a CRM/LRM manager sample plus the native CFS
``ha/crm_commands`` queue the agent peeks at with a static ``perl`` call.

The agent only trusts HA evidence that is fresh (CRM and per-node LRM timestamps) with typed
``node_request`` entries and a readable queue, so a hand-written constant would go stale mid-run. ``HAFrames`` stamps every sample from its clock when it is read.
Deliberately invalid test data (missing, stale, malformed) stays hand-written in the tests;
nothing here repairs it."""
import json
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional

MANAGER_PATH = "/cluster/ha/status/manager_status"
QUEUE_KEY = "perl"  # the fake-``_run`` key of the native queue read (argv[0])

# The last manager sample served by any HAFrames and its per-node request flags: the first of each
# pair is the typed ``node_request`` entry, the second a queued enable line in the CFS spool.
_LAST: Dict[str, Any] = {"body": None, "flags": {}}


def reset() -> None:
    """Forget the last manager sample, so a test never inherits another test's native frame."""
    _LAST["body"], _LAST["flags"] = None, {}


def frame_clock(start: Optional[float] = None, step: float = 1.0) -> Callable[[], float]:
    """A fake wall clock that moves ``step`` seconds on every call, so each frame is newer."""
    now = [time.time() if start is None else start]

    def _tick() -> float:
        """Return the current fake time, then advance it."""
        value = now[0]
        now[0] += step
        return value
    return _tick


class HAFrames:
    """One cluster's HA state. ``manager()`` is a pvesh answer for the full manager status.

    ``lrm`` overrides a node's LRM fields (``None`` omits that node's LRM); ``flags`` gives a node's
    ``(maintenance-requested, maintenance-request-queued)`` pair for the native frame (default clear)."""

    def __init__(self, node_status: Dict[str, str], services: Optional[Dict[str, Any]] = None, *,
                 master: Optional[str] = None, lrm: Optional[Dict[str, Any]] = None,
                 flags: Optional[Dict[str, Any]] = None, clock: Callable[[], float] = time.time):
        """Remember the cluster shape; nothing is stamped until a sample is read."""
        self.node_status = dict(node_status)
        self.services = {} if services is None else services
        self.master = master or next(iter(node_status))
        self.lrm = lrm or {}
        self.flags = flags or {}
        self.clock = clock

    def body(self) -> Dict[str, Any]:
        """A fresh manager-status body: CRM and every LRM stamped with the clock's current time."""
        stamp = self.clock()
        lrms = {}
        for name, crm in self.node_status.items():
            spec = self.lrm.get(name, {})
            if spec is None:
                continue
            base = ({"mode": "maintenance", "state": "maintenance"} if crm == "maintenance"
                    else {"mode": "active", "state": "active"})
            lrms[name] = {**base, "timestamp": stamp, **spec}
        ms = {"master_node": self.master, "timestamp": stamp,
              "node_status": dict(self.node_status), "service_status": self.services}
        requests = {name: {"maintenance": 1} for name, (requested, _) in self.flags.items() if requested}
        if requests:
            ms["node_request"] = requests
        return {"manager_status": ms, "lrm_status": lrms}

    def manager(self) -> Any:
        """Serve the manager status as ``(rc, body)`` and remember it for the native frame."""
        body = self.body()
        _LAST["body"], _LAST["flags"] = body, self.flags
        return 0, body


def queue_answer(lines: Optional[list] = None) -> Any:
    """The ``perl`` answer for the CFS command queue: a JSON string of raw spool lines. By default it
    holds one ``enable-node-maintenance`` line for every node whose queued flag is set."""
    if lines is None:
        lines = [f"enable-node-maintenance {name}" for name, (_, queued) in _LAST["flags"].items() if queued]
    return 0, json.dumps("\n".join(lines))


def fake_ms(states: Dict[str, str], services: Optional[Dict[str, Any]], read_index: int) -> Dict[str, Any]:
    """The manager status a faked ``_ha_state`` returns. Its LRM stamps are truthful: the first read
    (before a disable is dispatched) is older than dispatch, every later read is newer than it."""
    stamp = time.time() - 5 if read_index == 0 else time.time() + 1
    return {"node_status": dict(states), "service_status": dict(services or {}),
            "_ha_lrm_timestamps": {name: stamp for name in states}}


def ha_outputs(frames: HAFrames) -> Dict[str, Callable[[], Any]]:
    """Both pvesh paths the agent reads for one HA cluster, as dynamic answers."""
    return {MANAGER_PATH: frames.manager, QUEUE_KEY: queue_answer}


def bodies(frames: HAFrames) -> Dict[str, Callable[[], Any]]:
    """Like ``ha_outputs`` but each answer is the bare JSON body, for fakes that pick the rc themselves."""
    return {MANAGER_PATH: lambda: frames.manager()[1], QUEUE_KEY: lambda: queue_answer()[1]}


def answer(value: Any) -> Any:
    """Resolve a fake pvesh answer: a callable is evaluated when the path is read."""
    return value() if callable(value) else value


def clock_module(real_time: Callable[[], float], monotonic: Callable[[], float] = time.monotonic):
    """A stand-in for the ``time`` module inside pve_cmds only, with controllable clocks."""
    return SimpleNamespace(time=real_time, monotonic=monotonic, sleep=time.sleep)


def render(body: Any) -> bytes:
    """Encode a fake answer body the way pvesh prints it."""
    return (body if isinstance(body, str) else json.dumps(body)).encode()
