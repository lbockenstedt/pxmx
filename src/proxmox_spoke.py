"""pxmx spoke — ``ProxmoxSpoke``, the multi-agent bridge.

Bridges the LM Hub control plane to one or more pxmx host agents. The spoke
itself never touches Proxmox directly — it forwards Hub commands to the right
agent (by canonical ``<cluster_name>/<node>/<vmid>`` VM key) and relays agent
telemetry/events back to the Hub. Inherits ``BaseSpoke`` for the common
connect/auth/dispatch loop. Audience: pxmx developers; see the repo
``ARCHITECTURE.md`` for topology and the ``ProxmoxSpoke`` class docstring for
the canonical VM identity key.
"""

# asyncio queries agents in parallel; logging reports routing problems.
import asyncio
import json
import logging
import shlex
from typing import Any, Dict, List, Optional, Tuple

# Import BaseSpoke from the flat deploy layout, or from the repo layout in development.
try:
    from base_spoke import BaseSpoke
except ImportError:
    from core.src.base_spoke import BaseSpoke

# Spoke-side Proxmox command builder (#4): the spoke constructs pvesh/qm/pct
# command strings and sends them to the dumb Agent as RUN_COMMAND; the Agent just
# executes them. Migrated families live in pve_cmd_builder (one family per
# commit). The Agent's old typed handlers stay as a rollback fallback. Moved to
# the shared lm/core/src (alongside base_spoke) so a cs spoke hosting its own
# Proxmox agent can answer GET_NODE_STATS/PXMX_LIST_VMS too — see
# pxmx_node_vm_aggregation below.
try:
    import pve_cmd_builder  # noqa: E402
except ImportError:
    from core.src import pve_cmd_builder  # type: ignore  # noqa: E402

# Shared node-stats / VM-list aggregation (also used by cs spokes hosting
# their own Proxmox agent) — see core/src/messaging/pxmx_node_vm_aggregation.py.
try:
    from core.src.messaging import pxmx_node_vm_aggregation as _pxmx_agg
except ImportError:
    from messaging import pxmx_node_vm_aggregation as _pxmx_agg  # type: ignore  # noqa: E402

# Dedicated logger for this spoke.
logger = logging.getLogger("ProxmoxSpoke")


def _filter_stale_remote_usb_config(current: dict, incoming: dict) -> dict:
    """Drop unversioned or stale USB state without losing unrelated config."""
    # Validate the incoming config and inspect the saved revision.
    if not isinstance(incoming, dict):
        raise ValueError("Agent config must be an object")
    current_revision = current.get("remote_usb_revision")
    valid_current = (
        isinstance(current_revision, int)
        and not isinstance(current_revision, bool)
        and current_revision >= 0
    )
    # Prevent legacy partial updates from replacing an established USB pairing.
    if "remote_usb_revision" not in incoming:
        if valid_current and "remote_usb" in incoming:
            return {key: value for key, value in incoming.items() if key != "remote_usb"}
        return incoming
    # Reject malformed and out-of-order revisions while preserving other keys.
    revision = incoming.get("remote_usb_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Remote USB config revision must be a non-negative integer")
    if valid_current and revision < current_revision:
        return {
            key: value for key, value in incoming.items()
            if key not in {"remote_usb", "remote_usb_revision"}
        }
    return incoming


def _vm_destroy_cmd(vmid, kind: str) -> str:
    """``qm``/``pct destroy <vmid> --purge``, preferring the shared builder.

    The spoke and the vendored ``lm/core`` module deploy independently, so a
    spoke that self-updates before the hub still has to work: fall back to
    building the string here when the installed ``pve_cmd_builder`` predates
    ``vm_destroy_cmd``. Identical output either way."""
    # Use the shared builder if this version has it.
    fn = getattr(pve_cmd_builder, "vm_destroy_cmd", None)
    if callable(fn):
        return fn(vmid, kind)
    # Otherwise build the same command string here.
    return f"{'pct' if kind == 'lxc' else 'qm'} destroy {int(vmid)} --purge"


def _recover_snapshot_cmd(vmid: Any, kind: str, name: str) -> str:
    """``unlock`` then force-delete a stuck snapshot, preferring the shared
    builder. Same independent-deployment caveat as ``_vm_destroy_cmd``: fall
    back to building the string here when the installed ``pve_cmd_builder``
    predates ``unlock_and_force_delete_cmd``. Identical output either way."""
    fn = getattr(pve_cmd_builder, "unlock_and_force_delete_cmd", None)
    if callable(fn):
        return fn(vmid, kind, name)
    bin_ = "pct" if kind == "lxc" else "qm"
    # qm delsnapshot has --force; pct delsnapshot does not — keep LXC plain.
    force = "" if kind == "lxc" else " --force"
    return (f"{bin_} unlock {int(vmid)} 2>/dev/null || true; "
            f"{bin_} delsnapshot {int(vmid)} {shlex.quote(name)}{force}")


def _norm_mac(raw: str) -> str:
    """Normalize a MAC to lower-colon form (aa:bb:cc:dd:ee:ff) to match the
    hub-normalized query. Tolerates dash/colon/space separators and trailing
    whitespace; returns the input lowercased if parsing is ambiguous."""
    # Empty input stays empty.
    if not raw:
        return ""
    # Lower-case and convert dashes/spaces/dots into colon form.
    s = str(raw).strip().lower().replace("-", ":").replace(" ", "").replace(".", "")
    parts = [p for p in s.split(":") if p]
    # Six parts: pad each to two digits and rejoin.
    if len(parts) == 6:
        return ":".join(p.zfill(2) for p in parts)
    # Anything else: return the cleaned string unchanged.
    return s


class ProxmoxSpoke(BaseSpoke):
    """
    Proxmox integration spoke.

    Acts as a bridge between the LM hub and one or more Proxmox agents
    (pxmx-agent processes running on Proxmox hosts).  Multiple agents can
    connect simultaneously — each represents a separate Proxmox installation
    or cluster.

    VM identity — vmid alone is not globally unique (it resets per cluster).
    The canonical unique key for any VM/CT is:

        "<cluster_name>/<node>/<vmid>"

    where cluster_name is the Proxmox cluster name, or the Proxmox host's
    hostname when the node is not part of a cluster.
    """

    def __init__(self, spoke_id: str, config: Dict[str, Any], control_plane=None):
        """Initialize ProxmoxSpoke instance and session caches."""
        # Base spoke setup, plus the control plane that talks to the agents.
        super().__init__(spoke_id, config)
        self.control_plane = control_plane
        # Per-agent telemetry cache: agent_id → latest telemetry data blob
        self.telemetry_cache: Dict[str, Any] = {}
        # Per-agent Proxmox API config (host/user/password) — persists across reconnects
        self.agent_configs: Dict[str, Any] = {}
        # VNC console: session_id → agent_id, so inbound VNC_FRAME_DOWN /
        # VNC_DISCONNECT from the hub route to the agent that owns the session
        # (recorded when VNC_START passes through). Cleared on VNC_DISCONNECT.
        self.vnc_sessions: Dict[str, str] = {}
        # Host-shell (xterm terminal): session_id → agent_id (same pattern as
        # vnc_sessions), so SHELL_IN/RESIZE/DISCONNECT route to the owning agent.
        self.shell_sessions: Dict[str, str] = {}
        self._maintenance_enable_lock = asyncio.Lock()

    async def _maintenance_cluster_view(self, agent_id: str, status: Dict[str, Any]
                                         ) -> Tuple[str, bool, List[str]]:
        """Use fresh v2 topology, or a read-only native probe for a legacy singleton."""
        if status.get("maintenance_safety_v2") is True:
            members, clustered = status.get("cluster_members"), status.get("clustered")
            local = status.get("node")
        else:
            # A stats fallback can omit offline peers; only /cluster/status proves standalone.
            reply = await self.control_plane.send_to_agent(
                "RUN_COMMAND",
                {"command": "pvesh get /cluster/status --output-format json",
                 "allow_shell": True, "timeout": 4},
                agent_id=agent_id, timeout=5)
            if not pve_cmd_builder.runner_ok(reply):
                raise RuntimeError("the owning agent's cluster topology is unreadable")
            if pve_cmd_builder._runner_dict(reply).get("truncated") is True:
                raise RuntimeError("the owning agent's cluster topology is incomplete")
            rows = json.loads(pve_cmd_builder.runner_stdout(reply))
            if (not isinstance(rows, list) or any(not isinstance(row, dict)
                    or row.get("type") not in ("node", "cluster") for row in rows)):
                raise RuntimeError("the owning agent's cluster topology is malformed")
            nodes = [row for row in rows if row["type"] == "node"]
            clusters = [row for row in rows if row["type"] == "cluster"]
            locals_ = [row for row in nodes if type(row.get("local")) in (int, bool)
                       and row["local"] == 1]
            if len(locals_) != 1 or not (len(clusters) == 1 or (not clusters and len(nodes) == 1)):
                raise RuntimeError("the owning agent's cluster topology is ambiguous")
            members, clustered, local = [row.get("name") for row in nodes], bool(clusters), locals_[0].get("name")
        if (type(clustered) is not bool or not isinstance(members, list) or not members
                or any(not isinstance(name, str) or not name.strip() for name in members)
                or len(set(members)) != len(members) or local not in members):
            raise RuntimeError("complete cluster membership is not verified")
        return local, clustered, members

    async def _forward_maintenance_enable(self, agent_id: Optional[str], command: str,
                                           data: Dict[str, Any]) -> Dict[str, Any]:
        """Serialize OS and manual enables; every non-target owner must prove fresh clearance."""
        if not self.control_plane:
            return {"status": "ERROR", "maintenance_maybe_enabled": False,
                    "message": "Control plane not initialised; no enable was sent"}
        acquired = False
        forwarded = False
        try:
            # Resolve the owning agent while every enable shares the same dispatch lock.
            await asyncio.wait_for(self._maintenance_enable_lock.acquire(), timeout=4)
            acquired = True
            agents = self.control_plane.connected_agents or {}
            if not isinstance(agents, dict) or any(not isinstance(info, dict) for info in agents.values()):
                raise RuntimeError("the connected agent registry is malformed")
            if agent_id and agent_id not in agents:
                raise RuntimeError("the request's owning cluster agent is not connected")
            if command == "PXMX_NODE_MAINTENANCE":
                node = str(data.get("node") or "").casefold().split(".")[0]
                context = agents.get(agent_id, {}).get("cluster_name") if agent_id else None
                owners = [aid for aid, info in agents.items()
                          if str(info.get("hostname") or "").casefold().split(".")[0] == node
                          and (context is None or info.get("cluster_name") == context)]
                if len(owners) != 1:
                    raise RuntimeError("the target's unique owning agent is not connected")
                agent_id = owners[0]
            if not agent_id or agent_id not in agents:
                raise RuntimeError("the target's owning agent is not connected")
            target = await self.control_plane.send_to_agent(
                "OS_MAINTENANCE", {"action": "status"}, agent_id=agent_id, timeout=5)
            if not isinstance(target, dict):
                raise RuntimeError("the owning agent returned no maintenance verdict")
            local, clustered, members = await self._maintenance_cluster_view(agent_id, target)
            if str(agents[agent_id].get("hostname") or "").casefold().split(".")[0] != local.casefold().split(".")[0]:
                raise RuntimeError("the agent's fresh topology does not identify its own host")
            if not clustered and len(members) == 1 and target.get("maintenance_safety_v2") is not True:
                if (command != "OS_MAINTENANCE" or target.get("status") != "SUCCESS"
                        or target.get("maintenance") is not False or target.get("draining") is not False
                        or ("busy" in target and target["busy"] is not False)):
                    raise RuntimeError("the legacy standalone host is not verified clear")
            else:
                cluster = agents[agent_id].get("cluster_name")
                if not isinstance(cluster, str) or not cluster:
                    raise RuntimeError("the owning cluster identity is unavailable")
                # Match every full member before concurrently reading its own agent's live proof.
                owners = {}
                for name in members:
                    matches = [aid for aid, info in agents.items()
                               if info.get("cluster_name") == cluster
                               and str(info.get("hostname") or "").casefold().split(".")[0]
                               == name.casefold().split(".")[0]]
                    if len(matches) != 1:
                        raise RuntimeError(f"{name} has no unique connected owning agent")
                    owners[name] = matches[0]

                async def read_owner(name: str) -> Dict[str, Any]:
                    """Read every scoped owner's current verdict without serial long waits."""
                    if owners[name] == agent_id:
                        return target
                    return await self.control_plane.send_to_agent(
                        "OS_MAINTENANCE", {"action": "status"}, agent_id=owners[name], timeout=5)

                replies = await asyncio.gather(*(read_owner(name) for name in members))
                for name, reply in zip(members, replies):
                    # An idle own target already in HA maintenance is an idempotent manual
                    # request only with recorded pending ownership (intent True), which stays
                    # pending until verified disable; untracked maintenance is never adopted.
                    # Never relax peer clearance, live proof, or busy/draining checks.
                    idempotent = (command == "PXMX_NODE_MAINTENANCE" and name == local
                                  and isinstance(reply, dict) and reply.get("maintenance") is True
                                  and reply.get("maintenance_intent_pending") is True)
                    if (not isinstance(reply, dict) or reply.get("status") != "SUCCESS"
                            or reply.get("maintenance_safety_v2") is not True
                            or reply.get("node") != name or reply.get("cluster_members") != members
                            or reply.get("clustered") is not clustered
                            or reply.get("busy") is not False or reply.get("draining") is not False
                            or (not idempotent and (reply.get("maintenance") is not False
                                or reply.get("maintenance_intent_pending") is not False))):
                        raise RuntimeError(f"{name} is not verified out of maintenance")
            # The agent saves its reservation before ACK; hold the lock through that reply.
            payload = {**data, "_maintenance_guarded": True}
            forwarded = True
            return await self._send_enable(command, payload, agent_id)
        except (asyncio.TimeoutError, RuntimeError, ValueError, ConnectionError) as exc:
            if forwarded:
                logger.warning("Maintenance enable outcome unknown: %s", exc)
                return {"status": "ERROR", "maintenance_maybe_enabled": True,
                        "message": "maintenance enable outcome unknown; verify this host before continuing"}
            reason = "a safety check did not respond" if isinstance(exc, asyncio.TimeoutError) else str(exc)
            logger.warning("Maintenance enable refused before forwarding: %s", reason)
            return {"status": "ERROR", "maintenance_maybe_enabled": False,
                    "message": f"cluster safety verification failed: {reason}; no enable was sent"}
        finally:
            if acquired:
                self._maintenance_enable_lock.release()

    @staticmethod
    def _maintenance_timeout(command: str) -> float:
        """Both maintenance protocols allow the verified 40s HA recovery poll; other commands stay unchanged."""
        return 50.0 if command in ("OS_MAINTENANCE", "PXMX_NODE_MAINTENANCE") else 15.0

    async def _send_enable(self, command: str, payload: Dict[str, Any],
                           agent_id: Optional[str]) -> Dict[str, Any]:
        """Send the final enable; once it is on the wire, any failure means the outcome is unknown."""
        try:
            reply = await self.control_plane.send_to_agent(
                command, payload, agent_id=agent_id, timeout=self._maintenance_timeout(command))
        # Any exception after dispatch (timeout, drop, bug) may still have enabled maintenance.
        except Exception as exc:
            logger.warning("Maintenance enable outcome unknown: %s", exc)
            return self._unknown_enable_outcome()
        return self._classify_enable_reply(reply)

    @staticmethod
    def _unknown_enable_outcome() -> Dict[str, Any]:
        """Reply for an enable whose result is unknown: the host may already be in maintenance."""
        return {"status": "ERROR", "maintenance_maybe_enabled": True,
                "message": "maintenance enable outcome unknown; verify this host before continuing"}

    @classmethod
    def _classify_enable_reply(cls, reply: Any) -> Dict[str, Any]:
        """Trust a SUCCESS or an explicit bool marker; anything else is unknown, because it was sent."""
        # A valid SUCCESS passes through unchanged.
        if isinstance(reply, dict) and reply.get("status") == "SUCCESS":
            return reply
        # An exact bool marker is kept: False is the SDK's known pre-dispatch refusal, True is post-dispatch.
        if isinstance(reply, dict) and isinstance(reply.get("maintenance_maybe_enabled"), bool):
            return reply
        # Log only the shape of the reply, never its payload.
        logger.warning("Maintenance enable reply not verifiable (%s)",
                       reply.get("status") if isinstance(reply, dict) else type(reply).__name__)
        # A dict keeps its message but is forced to unknown; a non-dict is unknown outright.
        if isinstance(reply, dict):
            return {**reply, "status": "ERROR", "maintenance_maybe_enabled": True}
        return cls._unknown_enable_outcome()

    async def _forward_agent_command(self, agent_id: Optional[str], command: str,
                                      data: Dict[str, Any]) -> Dict[str, Any]:
        """Both relay entrypoints share the guard; status and recovery never wait for enables."""
        action = data.get("action")
        if ((command == "OS_MAINTENANCE" and isinstance(action, str)
             and (action == "enable" or action.startswith("enable-preflight:")))
                or (command == "PXMX_NODE_MAINTENANCE" and data.get("enable") is True)):
            return await self._forward_maintenance_enable(agent_id, command, data)
        if command == "PXMX_NODE_MAINTENANCE" and data.get("enable") is False:
            # Recover through the owner whenever connected; remote ACK remains the offline fallback.
            agents = self.control_plane.connected_agents or {}
            context = agents.get(agent_id, {}).get("cluster_name") if agent_id else None
            node = str(data.get("node") or "").casefold().split(".")[0]
            owners = [aid for aid, info in agents.items()
                      if str(info.get("hostname") or "").casefold().split(".")[0] == node
                      and (context is None or info.get("cluster_name") == context)]
            if len(owners) == 1:
                agent_id = owners[0]
        return await self.control_plane.send_to_agent(
            command, data, agent_id=agent_id, timeout=self._maintenance_timeout(command))

    @staticmethod
    def _deep_merge_dicts(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively merge *override* into *base*.

        Non-dict leaves (including lists and booleans) from *override* replace
        the corresponding value in *base*.  Nested dicts are merged recursively.
        """
        result = dict(base)
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = ProxmoxSpoke._deep_merge_dicts(result[key], value)
            else:
                result[key] = value
        return result

    async def handle_command(self, command_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Route a Hub command to the right agent or handle spoke-local (GET_VERSION/UPDATE_CONFIG)."""
        # Commands are matched case-insensitively.
        cmd = command_type.upper()

        # Report the spoke's own version and commit.
        if cmd == "GET_VERSION":
            return {"status": "SUCCESS", "version": self.get_version(),
                    "commit_sha": self.get_local_commit()}

        # New config: forward it to one agent, or to all of them.
        if cmd == "UPDATE_CONFIG":
            self.config = data
            if self.control_plane:
                agent_id = data.get("agent_id")
                if agent_id:
                    return await self.control_plane.send_to_agent("UPDATE_CONFIG", data, agent_id=agent_id)
                results = await self.control_plane.broadcast_to_agents("UPDATE_CONFIG", data)
                return {"status": "SUCCESS", "results": results}
            return {"status": "SUCCESS", "message": "Config updated (no agents connected)"}

        if cmd == "PXMX_RETAG_TENANT":
            # Cross-tenant migration: re-tag VMs carrying old_tag -> new_tag on
            # every managed node. Broadcast to all agents (returns a LIST of
            # {agent_id, **res}); unwrap each agent's result + aggregate counts.
            # Needs connected agents.
            if not self.control_plane:
                return {"status": "ERROR", "message": "no control plane / agents connected"}
            results = await self.control_plane.broadcast_to_agents("PXMX_RETAG_TENANT", data)

            def _agent_result(item):
                """Unwrap one agent's broadcast result to its inner data dict."""
                # Non-dict results contribute nothing.
                if not isinstance(item, dict):
                    return {}
                # Responses nest the data under payload.data.
                p = item.get("payload")
                if isinstance(p, dict) and isinstance(p.get("data"), dict):
                    return p["data"]
                return item

            # Add up the counts; any non-success makes the overall result PARTIAL.
            unwrapped = [_agent_result(r) for r in (results or [])]
            total = sum(int(u.get("count", 0) or 0) for u in unwrapped)
            any_err = any(u.get("status") not in ("SUCCESS", None) for u in unwrapped)
            return {"status": "PARTIAL" if any_err else "SUCCESS",
                    "retagged": total, "results": results,
                    "message": f"re-tagged {total} VM(s) across {len(unwrapped)} node(s)"}

        if cmd == "SET_AGENT_CONFIG":
            # Push a Proxmox API config to one agent.
            agent_id = data.get("agent_id")
            cfg = data.get("config", {})
            if not agent_id:
                return {"status": "ERROR", "message": "Missing agent_id"}
            if not isinstance(cfg, dict):
                return {"status": "ERROR", "message": "config must be an object"}
            # Persist so config is re-pushed on reconnect — deep-merge so
            # partial updates (runtime keys only) do not drop sibling keys.
            existing = self.agent_configs.get(agent_id)
            try:
                cfg = _filter_stale_remote_usb_config(
                    existing if isinstance(existing, dict) else {}, cfg)
            except ValueError as exc:
                return {"status": "ERROR", "message": str(exc)}
            if isinstance(existing, dict):
                cfg = self._deep_merge_dicts(existing, cfg)
            self.agent_configs[agent_id] = cfg
            # Send the full merged config to the agent.
            if self.control_plane:
                return await self.control_plane.send_to_agent("UPDATE_CONFIG", cfg, agent_id=agent_id)
            return {"status": "ERROR", "message": "Agent not connected"}

        # List the connected agents.
        if cmd == "GET_AGENTS":
            return self._get_agents()

        # Hub relay commands aimed at one agent.
        if cmd == "SPOKE_RELAY":
            target = data.get("target_agent_id")
            command = data.get("command")
            # Approve or revoke a pending agent.
            if command == "APPROVAL_SUCCESS" and target and self.control_plane:
                await self.control_plane.approve_pending_agent(target)
                return {"status": "SUCCESS", "message": f"Agent {target} approved"}
            if command == "REVOKE_AGENT" and target and self.control_plane:
                await self.control_plane.revoke_agent(target)
                return {"status": "SUCCESS", "message": f"Agent {target} disconnected"}
            # Generic forward: relay an arbitrary command + payload to a specific
            # agent (e.g. CS_COMMAND). The agent's dispatch handles it and its
            # AGENT_RESPONSE data is returned to the hub. send_to_agent enforces
            # the 15s sync window — only fast commands belong here; long ops use
            # the accepted+progress pattern (later phase).
            if command and target and self.control_plane:
                inner = data.get("data") or {}
                return await self._forward_agent_command(target, command, inner)
            return {"status": "ERROR", "error": "Unknown relay command"}

        # Per-node CPU/memory stats.
        if cmd == "GET_NODE_STATS":
            return await self._get_node_stats(data)

        # VM list — aggregated from all agents
        if cmd in ("PXMX_LIST_VMS", "GET_VM_LIST", "AGENT_GET_VM_LIST"):
            return await self._list_vms(data)

        # Global VM search.
        if cmd == "SEARCH_VMS":
            # Hub sends the new global-search payload; pass through scope fields
            # so _search_vms can enforce the spoke-side scoping rule.
            return await self._search_vms({
                **data,
                "tag_filter": data.get("proxmox_tag") or "",
                "is_admin": bool(data.get("is_admin")),
            })

        # Details for one VM.
        if cmd == "GET_VM_INFO":
            return await self._get_vm_info(data)

        # Hypervisors view VM lifecycle (unguarded — any vmid; cs_guard does NOT
        # apply — these are real tenant VMs, not the sim 90000 floor).
        # #4 migration: the spoke builds the qm/pct/pvesm/vzdump command string
        # and sends it as RUN_COMMAND; the dumb Agent just runs it. start/stop/
        # snapshot are foreground (await + check rc); reboot/backup are fire-and-
        # forget (backgrounded). The Agent's old typed PXMX_VM_ACTION handler
        # stays as a rollback fallback.
        if cmd == "PXMX_VM_ACTION":
            agent_id = self._resolve_agent_for_vm(data)
            if not agent_id:
                return {"status": "ERROR", "message": "No agents connected"}
            return await self._vm_action_via_agent(agent_id, data)

        # Bulk VM lifecycle: ONE action over MANY VMs. The spoke groups items by
        # owning agent (unique_id → cluster → agent) and runs them CONCURRENTLY
        # per agent (6-semaphore, mirroring the Agent's _bulk_one) via RUN_COMMAND
        # — send_to_agent multiplexes in-flight requests per agent — then merges
        # the per-item results. One VM's failure never sinks the rest.
        if cmd == "PXMX_VM_ACTION_BULK":
            return await self._route_vm_bulk(data)

        # Clone-from-template: a tenant clones a template-pool VM. Routed to the
        # agent on the template's node via the template unique_id (cluster prefix)
        # — qm/pct clone operates on the local template.
        # #4 migration: the spoke orchestrates 3 RUN_COMMAND round-trips —
        # /cluster/nextid (atomic free VMID, no TOCTOU) → qm/pct clone → qm/pct
        # set --tags (best-effort) — + a template-config tag read. The Agent's
        # old typed PXMX_CLONE_VM handler stays as a rollback fallback.
        if cmd == "PXMX_CLONE_VM":
            agent_id = self._resolve_agent_for_vm(data)
            if not agent_id:
                return {"status": "ERROR", "message": "No agents connected"}
            return await self._clone_vm_via_agent(agent_id, data)

        # Proxmox resource pool list for the clone/create-VM UI's pool dropdown.
        # Aggregated across every connected agent (each reports its cluster's
        # pools). 15s window per agent — all agents queried in PARALLEL
        # (asyncio.gather) so total wall time is ~one agent's, not N×15s.
        #
        # #4 migration: the spoke builds `pvesh get /pools` and sends it as
        # RUN_COMMAND; the dumb Agent just runs it + returns stdout. The spoke
        # parses the JSON (parse_pools) and adds the cluster field. The Agent's
        # old typed PXMX_LIST_POOLS handler stays as a rollback fallback (a
        # rolled-back spoke still uses the typed path; RUN_COMMAND is a generic
        # primitive present on every agent, so a new spoke works against any).
        # Collect pools from every agent in parallel.
        if cmd == "PXMX_LIST_POOLS":
            pools: list = []
            if self.control_plane:
                agent_items = list((self.control_plane.connected_agents or {}).items())

                async def _pools_one(aid, info):
                    """Ask one agent for its pools and tag each with that agent's cluster name."""
                    # Cluster name for tagging (falls back to the agent id).
                    cluster = info.get("cluster_name", aid)
                    out: list = []
                    # Run `pvesh get /pools` on the agent and parse the JSON.
                    try:
                        r = await self.control_plane.send_to_agent(
                            "RUN_COMMAND",
                            {"command": pve_cmd_builder.list_pools_cmd(),
                             "allow_shell": True, "timeout": 12},
                            agent_id=aid, timeout=15.0)
                        for p in pve_cmd_builder.parse_pools(r):
                            out.append({"poolid": p.get("poolid"),
                                        "comment": p.get("comment", ""),
                                        "cluster": cluster})
                    # A slow or failing agent just contributes no pools.
                    except Exception as e:
                        logger.debug("list_pools agent %s failed: %s", aid, e)
                    return out

                # Query all agents at once and merge the results.
                for chunk in await asyncio.gather(
                        *[_pools_one(aid, info) for aid, info in agent_items]):
                    pools.extend(chunk)
            return {"status": "SUCCESS", "pools": pools}

        # ISO listing for the create-VM-from-ISO flow. Scoped to a node: route
        # to the agent that owns the node (agent_id passed by the hub, resolved
        # from /api/pxmx/nodes). Falls back to the first agent.
        #
        # #4 migration: multi-round-trip (the Agent's list_node_isos was a
        # multi-step pvesh sequence). The spoke: (1) RUN_COMMANDs the node's
        # storage list, picks iso-content storages; (2) RUN_COMMANDs each iso
        # storage's content; (3) flattens the .iso items. The Agent stays a dumb
        # executor; the spoke does the parse/flatten the Agent used to do. The
        # Agent's old typed PXMX_LIST_ISOS handler stays as a rollback fallback.
        if cmd == "PXMX_LIST_ISOS":
            # Find the agent for this node (explicit id, else by node name).
            agent_id = data.get("agent_id")
            if not agent_id:
                agent_id = self._agent_for_node(data.get("node", ""))
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for node"}
            # Node and cluster name for the results.
            node = data.get("node", "") or ""
            cluster = ((self.control_plane.connected_agents or {})
                        .get(agent_id, {}).get("cluster_name", agent_id))
            isos: list = []
            # Ask the agent for its storages and keep those that hold ISOs.
            try:
                r = await self.control_plane.send_to_agent(
                    "RUN_COMMAND",
                    {"command": pve_cmd_builder.list_storages_cmd(node),
                     "allow_shell": True, "timeout": 12},
                    agent_id=agent_id, timeout=15.0)
                iso_storages = pve_cmd_builder.storage_names_for_content(r, "iso")
                # One content round-trip per iso storage (typically 1-2/node).
                for storage in iso_storages:
                    try:
                        r2 = await self.control_plane.send_to_agent(
                            "RUN_COMMAND",
                            {"command": pve_cmd_builder.list_iso_content_cmd(node, storage),
                             "allow_shell": True, "timeout": 12},
                            agent_id=agent_id, timeout=15.0)
                        # Parse the .iso entries from this storage.
                        isos.extend(pve_cmd_builder.parse_iso_items(r2, storage))
                    # One failing storage doesn't stop the others.
                    except Exception as e:  # noqa: BLE001 - one storage failing ≠ all
                        logger.debug("iso content %s/%s failed: %s",
                                      node, storage, e)
            # Storage list failed: return whatever was collected (possibly nothing).
            except Exception as e:
                logger.debug("list_isos storage-list agent %s failed: %s",
                             agent_id, e)
            # Return the ISOs with the node and cluster.
            return {"status": "SUCCESS", "isos": isos,
                    "node": node, "cluster": cluster}

        # Storage list for the create-VM UI.
        if cmd == "PXMX_LIST_STORAGES":
            # Find the agent for this node (explicit id, else by node name).
            agent_id = data.get("agent_id")
            if not agent_id:
                agent_id = self._agent_for_node(data.get("node", ""))
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for node"}
            # Node, and the content type to filter on (default: VM disk images).
            node = data.get("node", "") or ""
            content_filter = data.get("content") or "images"
            # #4 migration: spoke builds `pvesh get /nodes/<node>/storage` and
            # sends it as RUN_COMMAND; the dumb Agent just runs it + returns
            # stdout. The spoke parses + filters by content (parse_storages) and
            # adds node/cluster. The Agent's old typed PXMX_LIST_STORAGES handler
            # stays as a rollback fallback. The agent's list_node_storages
            # always returns [] on failure (never raises) → SUCCESS w/ empty here.
            # Cluster name for the results.
            cluster = ((self.control_plane.connected_agents or {})
                        .get(agent_id, {}).get("cluster_name", agent_id))
            # Run `pvesh get /nodes/<node>/storage` on the agent and filter by content type.
            try:
                r = await self.control_plane.send_to_agent(
                    "RUN_COMMAND",
                    {"command": pve_cmd_builder.list_storages_cmd(node),
                     "allow_shell": True, "timeout": 18},
                    agent_id=agent_id, timeout=20.0)
                storages = pve_cmd_builder.parse_storages(r, content_filter)
            # Failure returns an empty list.
            except Exception as e:
                logger.debug("list_storages agent %s failed: %s", agent_id, e)
                storages = []
            # Return the storages with the node and cluster.
            return {"status": "SUCCESS", "storages": storages,
                    "node": node, "cluster": cluster}

        # Drive health report.
        if cmd == "PXMX_DRIVE_HEALTH":
            agent_id = data.get("agent_id")
            # Scoped to one agent or node.
            if agent_id or data.get("node"):
                # Resolve the agent from the node name if needed.
                if not agent_id:
                    agent_id = self._agent_for_node(data.get("node", ""))
                if not agent_id:
                    return {"status": "ERROR", "message": "No agent resolved for node"}
                # Cluster name for the result.
                cluster = ((self.control_plane.connected_agents or {})
                              .get(agent_id, {}).get("cluster_name", agent_id))
                # Ask the agent (30s, since smartctl is slow), unwrap the reply, and tag it with the
                # cluster.
                try:
                    r = await self.control_plane.send_to_agent(
                          "PXMX_DRIVE_HEALTH", {}, agent_id=agent_id, timeout=30.0)
                    result = r.get("payload", {}).get("data", r) if isinstance(r, dict) else r
                    if isinstance(result, dict):
                        result["cluster"] = cluster
                    return result
                # Agent failed: return an error with no drives.
                except Exception as e:
                    logger.debug("drive_health agent %s failed: %s", agent_id, e)
                    return {"status": "ERROR", "message": str(e), "drives": [], "cluster": cluster}
            # Unscoped: fan out to EVERY agent. There is one agent per server and
            # smartctl only sees local drives; this used to go to whichever agent
            # was first in the dict, so Diagnostics showed one server that rotated
            # as agents reconnected.
            # All connected agents; fail if there are none.
            agents = list(((self.control_plane.connected_agents if self.control_plane else None) or {}).items())
            if not agents:
                return {"status": "ERROR", "message": "No agent resolved for node"}
            async def _one(aid, info):
                """Fetch one agent's drive health report, tagged with its cluster and node."""
                # Ask the agent and unwrap the reply.
                try:
                    r = await self.control_plane.send_to_agent(
                        "PXMX_DRIVE_HEALTH", {}, agent_id=aid, timeout=30.0)
                    result = r.get("payload", {}).get("data", r) if isinstance(r, dict) else r
                    # Anything other than a dict is an invalid reply.
                    if not isinstance(result, dict):
                        raise ValueError("invalid reply")
                    # Copy the result and add the cluster and node names.
                    out = dict(result)
                    out["cluster"] = info.get("cluster_name", aid)
                    out["node"] = result.get("node") or info.get("hostname") or aid
                    return out
                # A failing agent becomes an error entry for its node.
                except Exception as e:
                    logger.debug("drive_health agent %s failed: %s", aid, e)
                    return {"node": info.get("hostname") or aid, "cluster": info.get("cluster_name", aid), "status": "ERROR", "message": str(e) or "invalid reply", "drives": []}
            # Query all agents in parallel and return one entry per node.
            return {"status": "SUCCESS", "nodes": list(await asyncio.gather(*[_one(aid, info) for aid, info in agents]))}

        # Install the HPE array CLI on a node.
        if cmd == "PXMX_INSTALL_SSACLI":
            # Find the agent for this node (explicit id, else by node name).
            agent_id = data.get("agent_id")
            if not agent_id:
                agent_id = self._agent_for_node(data.get("node", ""))
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for node"}
            # Cluster name for the result.
            cluster = ((self.control_plane.connected_agents or {})
                          .get(agent_id, {}).get("cluster_name", agent_id))
            # Ask the agent to install it (apt can take up to 2 minutes), then unwrap and tag the
            # reply.
            try:
                r = await self.control_plane.send_to_agent(
                      "PXMX_INSTALL_SSACLI", {}, agent_id=agent_id, timeout=120.0)
                result = r.get("payload", {}).get("data", r) if isinstance(r, dict) else r
                if isinstance(result, dict):
                    result["cluster"] = cluster
                return result
            # Agent failed: report the error.
            except Exception as e:
                logger.debug("install_ssacli agent %s failed: %s", agent_id, e)
                return {"status": "ERROR", "message": str(e), "installed": False, "cluster": cluster}

        # Create a new qemu VM from an ISO. Routed to the target node's agent
        # (agent_id from the hub, or resolved from the node). pvesh create is
        # cluster-wide so any agent in the cluster can create on any node.
        # #4 migration: the spoke orchestrates 2 RUN_COMMAND round-trips —
        # /cluster/nextid (atomic free VMID) → pvesh create /nodes/<node>/qemu
        # with the ISO/disk/memory/cores args + tenant tags. The Agent's old
        # typed PXMX_CREATE_VM handler stays as a rollback fallback.
        if cmd == "PXMX_CREATE_VM":
            # Find the agent for the target node, then create the VM through it.
            agent_id = data.get("agent_id")
            if not agent_id:
                agent_id = self._agent_for_node(data.get("node", ""))
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for node"}
            return await self._create_vm_via_agent(agent_id, data)

        # Hub-brokered cert install: the le spoke issued/renewed a Let's Encrypt
        # cert and the hub pushes INSTALL_CERT here to apply it to a Proxmox
        # node's pveproxy. Routed to the agent that owns the target node
        # (agent_id from the hub, or resolved from `identifier`/`node`); the
        # agent runs `pvenode cert set` on its local node. We can't predict how
        # fast the cert will install or how long pveproxy's restart will take on
        # a loaded node, so give the agent a generous window — 620s > the
        # agent's 600s pvenode wait so the relay never times out first and masks
        # a successful deploy. The agent verifies the deployed cert by
        # fingerprint on its own timeout, so a slow restart still reports SUCCESS.
        # The spoke never touches Proxmox directly.
        if cmd == "INSTALL_CERT":
            # Find the agent from the explicit id, else from the identifier or node name.
            agent_id = data.get("agent_id")
            if not agent_id:
                agent_id = self._agent_for_node(
                    data.get("identifier") or data.get("node") or "")
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for cert install"}
            # Forward the cert install with the long timeout and unwrap the reply.
            r = await self.control_plane.send_to_agent(
                "INSTALL_CERT", data, agent_id=agent_id, timeout=620.0)
            r = r.get("payload", {}).get("data", r) if isinstance(r, dict) else r
            return r if isinstance(r, dict) else {"status": "ERROR", "message": "agent returned no result"}

        # VNC console: agent fetches a Proxmox vncproxy {ticket, port} via local
        # pvesh (fast); the hub opens the authenticated WSS itself.

        # VNC console (agent-terminates-WSS): the hub tells the agent to open a
        # Proxmox vncwebsocket locally and relay frames over the existing
        # agent↔spoke↔hub WS. These are fire-and-forget (send_raw_to_agent) —
        # high-volume VNC_FRAME_DOWN must not block the hub-facing dispatch loop
        # awaiting an agent ack. VNC_START records session→agent so later
        # VNC_FRAME_DOWN/VNC_DISCONNECT resolve the agent without re-parsing
        # unique_id. Returns fast; the agent emits VNC_FRAME_UP/READY/ERROR/
        # DISCONNECT up via AGENT_RELAY_UP.
        if cmd == "VNC_START":
            # Find the owning agent: explicit id, a known session, or the cluster in the VM's
            # unique_id.
            session_id = data.get("session_id") or ""
            agent_id = data.get("agent_id")
            if not agent_id and session_id:
                agent_id = self.vnc_sessions.get(session_id)
            if not agent_id:
                # Resolve from the unique_id's cluster prefix
                # Match the cluster prefix of "<cluster>/<node>/<vmid>" to a connected agent.
                unique_id = data.get("unique_id") or ""
                if "/" in unique_id and self.control_plane:
                    cluster = unique_id.split("/")[0]
                    for aid, info in self.control_plane.connected_agents.items():
                        if info.get("cluster_name") == cluster:
                            agent_id = aid
                            break
            # No agent found: fail.
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for VNC_START"}
            # Remember which agent owns this session.
            if session_id:
                self.vnc_sessions[session_id] = agent_id
                # Phase 2: register the per-session relay token so a co-located edge
                # proxy can attach a /ws/console-relay leg (validated by the token)
                # and carry console bytes straight to this spoke (hub out of the
                # byte path). Additive — no-op when there's no relay_token/proxy.
                relay_token = data.get("relay_token")
                if relay_token and self.control_plane and hasattr(
                        self.control_plane, "register_console_relay"):
                    try:
                        self.control_plane.register_console_relay(
                            session_id, relay_token, agent_id, "vnc")
                    except Exception:  # noqa: BLE001
                        pass
            # Request/response (NOT send_raw_to_agent): the agent opens the
            # Proxmox vncwebsocket synchronously and returns the ticket, which
            # doubles as the RFB VNC password the browser's noVNC must present.
            # The hub relays it to the WebUI; without it noVNC auths with an
            # empty password and Proxmox drops the RFB session. 25s covers the
            # vncproxy POST + WSS open + first-use root@pam!lm-vnc token mint.
            r = await self.control_plane.send_to_agent(
                "VNC_START", data, agent_id=agent_id, timeout=25.0)
            return r

        # Forward a VNC frame to the session's agent without waiting for a reply.
        if cmd == "VNC_FRAME_DOWN":
            session_id = data.get("session_id") or ""
            agent_id = self.vnc_sessions.get(session_id)
            if agent_id:
                await self.control_plane.send_raw_to_agent(agent_id, "VNC_FRAME_DOWN", data)
            return {"status": "OK"}

        # End a VNC session: forget it, drop its relay, and tell the agent.
        if cmd == "VNC_DISCONNECT":
            session_id = data.get("session_id") or ""
            agent_id = self.vnc_sessions.pop(session_id, None)
            if hasattr(self.control_plane, "unregister_console_relay"):
                self.control_plane.unregister_console_relay(session_id)
            if agent_id:
                await self.control_plane.send_raw_to_agent(agent_id, "VNC_DISCONNECT", data)
            return {"status": "OK"}

        # Host-shell (xterm terminal) — same routing as VNC. SHELL_START records
        # session→agent (resolved from agent_id/unique_id); SHELL_IN/RESIZE are
        # fire-and-forget (high-volume keystrokes must not block the dispatch
        # loop); the agent emits SHELL_OUT/READY/ERROR/DISCONNECT up via AGENT_RELAY_UP.
        if cmd == "SHELL_START":
            # Find the owning agent: explicit id, a known session, the VM's cluster, or any agent.
            session_id = data.get("session_id") or ""
            agent_id = data.get("agent_id")
            if not agent_id and session_id:
                agent_id = self.shell_sessions.get(session_id)
            if not agent_id:
                # Match the cluster prefix of the VM's unique_id to a connected agent.
                unique_id = data.get("unique_id") or ""
                if "/" in unique_id and self.control_plane:
                    cluster = unique_id.split("/")[0]
                    for aid, info in self.control_plane.connected_agents.items():
                        if info.get("cluster_name") == cluster:
                            agent_id = aid
                            break
            # Last resort: the first connected agent.
            if not agent_id and self.control_plane and self.control_plane.connected_agents:
                agent_id = next(iter(self.control_plane.connected_agents))
            # No agent at all: fail.
            if not agent_id:
                return {"status": "ERROR", "message": "No agent resolved for SHELL_START"}
            # Remember which agent owns this session.
            if session_id:
                self.shell_sessions[session_id] = agent_id
                # Phase 2: register the relay token so a co-located edge proxy can
                # attach a /ws/console-relay leg for this shell session (same path
                # as VNC — agent_hosting forwards SHELL_* down + routes SHELL_ up).
                relay_token = data.get("relay_token")
                if relay_token and hasattr(self.control_plane, "register_console_relay"):
                    try:
                        self.control_plane.register_console_relay(
                            session_id, relay_token, agent_id, "shell")
                    except Exception:  # noqa: BLE001
                        pass
            # Ask the agent to start the shell and return its reply.
            return await self.control_plane.send_to_agent(
                "SHELL_START", data, agent_id=agent_id, timeout=20.0)

        # Forward keystrokes or a resize to the session's agent without waiting.
        if cmd in ("SHELL_IN", "SHELL_RESIZE"):
            session_id = data.get("session_id") or ""
            agent_id = self.shell_sessions.get(session_id)
            if agent_id:
                await self.control_plane.send_raw_to_agent(agent_id, cmd, data)
            return {"status": "OK"}

        # End a shell session: forget it, drop its relay, and tell the agent.
        if cmd == "SHELL_DISCONNECT":
            session_id = data.get("session_id") or ""
            agent_id = self.shell_sessions.pop(session_id, None)
            if hasattr(self.control_plane, "unregister_console_relay"):
                self.control_plane.unregister_console_relay(session_id)
            if agent_id:
                await self.control_plane.send_raw_to_agent(agent_id, "SHELL_DISCONNECT", data)
            return {"status": "OK"}

        # Everything below needs the control plane.
        if not self.control_plane:
            return {"status": "ERROR", "error": "Control plane not initialised"}

        # Fallback: forward raw command to a specific agent (agent_id in data) or first
        agent_id = data.get("agent_id")
        return await self._forward_agent_command(agent_id, command_type, data)

    # ── Agent registry ────────────────────────────────────────────────────────

    def _get_agents(self) -> Dict[str, Any]:
        """Return connected and pending Proxmox agents with node and VM summaries."""
        # No control plane: no agents.
        if not self.control_plane:
            return {"status": "SUCCESS", "agents": [], "pending_agents": []}
        # Summary of every connected agent.
        agents = []
        for aid, info in self.control_plane.connected_agents.items():
            agents.append({
                "agent_id":      aid,
                "hostname":      info.get("hostname", aid),
                "remote_ip":     info.get("remote_ip", ""),
                "cluster_name":  info.get("cluster_name", aid),
                "last_seen":     info.get("last_seen", 0),
                "nodes":         info.get("nodes", []),
                "vm_count":      len(info.get("vms", [])),
                "agent_metrics": info.get("agent_metrics", {}),
                "remote_usb":    info.get("remote_usb", {}),
                "version":       info.get("version", "unknown"),
                "status":        "connected",
            })
        # Agents waiting for approval.
        pending = [
            {"agent_id": aid, "status": "pending"}
            for aid in self.control_plane.pending_agents
        ]
        return {"status": "SUCCESS", "agents": agents, "pending_agents": pending}

    # ── Node stats / VM list ──────────────────────────────────────────────────
    # The actual logic now lives in the shared core/src/messaging/
    # pxmx_node_vm_aggregation module — the same code a cs spoke hosting its
    # own Proxmox agent (split-topology) uses to answer these commands, so
    # both host kinds behave identically. BaseControlPlane.handle_system_command
    # answers GET_NODE_STATS/PXMX_LIST_VMS directly (mirroring GET_AGENTS)
    # BEFORE any command reaches here, so the handle_command branches above
    # for those two commands are effectively unreachable in normal operation —
    # these methods stay as thin delegating wrappers purely so the OTHER
    # internal callers below (_search_vms, _all_vms_info, _single_vm_info)
    # keep working unchanged.

    async def _node_stats_from_agent(self, agent_id: str) -> Dict[str, Any]:
        """Fetch node metrics and telemetry from a specific agent."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg._node_stats_from_agent(self.control_plane, agent_id)

    async def _get_node_stats(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Aggregate node statistics across specified or connected agents."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg.get_node_stats(self.control_plane, data)

    async def _vms_from_agent(self, agent_id: str) -> Dict[str, Any]:
        """Fetch VM and container inventory from a specific agent."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg._vms_from_agent(self.control_plane, agent_id)

    async def _pool_map_from_agent(self, agent_id: str, _send, probe) -> Dict[Any, str]:
        """Retrieve resource pool mapping from an agent."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg._pool_map_from_agent(self.control_plane, agent_id, _send, probe)

    async def _annotate_vm_interfaces(self, agent_id: str, vms: List[Dict[str, Any]],
                                      _send) -> None:
        """Annotate VM inventory entries with network interface details."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg._annotate_vm_interfaces(vms, _send)

    async def _vm_interfaces(self, _send, v: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Query guest or config network interfaces for a VM."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg._vm_interfaces(_send, v)

    async def _list_vms(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Aggregate and filter VM list across all connected agents."""
        # Delegate to the shared aggregation module.
        return await _pxmx_agg.list_vms(self.control_plane, data)

    # ── VM search ─────────────────────────────────────────────────────────────

    async def _search_vms(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Search VMs/CTs by name/hostname, VMID, IP, or MAC (hub-normalized).

        Enforces the spoke-side scoping rule from the global-search payload:
        - proxmox_tag set → filter to that tenant's tagged VMs
        - no tag + admin → unscoped (all VMs)
        - no tag + non-admin → EMPTY results (never leak another tenant's VMs)
        The hub normalizes MACs to lower-colon form; VM MACs are normalized the
        same way before comparison."""
        # Search text (lower-case) and the caller's scope.
        q = (data.get("q") or "").strip().lower()
        tag_filter = data.get("tag_filter") or ""
        is_admin = bool(data.get("is_admin"))
        # No scope key + non-admin → fail-closed empty.
        if not tag_filter and not is_admin:
            return {"status": "SUCCESS", "results": [], "count": 0}
        # Any failure returns an error instead of crashing the spoke.
        try:
            # Get the VM list within the caller's scope.
            all_r = await self._list_vms({"tag_filter": tag_filter})
            if all_r.get("status") != "SUCCESS":
                return {"status": "ERROR",
                        "message": all_r.get("message") or all_r.get("error") or "list_vms failed",
                        "results": []}
            # Check each VM against the search text.
            results = []
            for vm in all_r.get("vms", []):
                # Text fields to match against.
                name = (vm.get("name") or "")
                hostname = (vm.get("hostname") or "")
                vmid_str = str(vm.get("vmid", ""))
                uid = (vm.get("unique_id") or "")
                cluster = (vm.get("cluster") or "")
                # Gather IPs + MACs across interfaces.
                ips = []
                macs = []
                # Accept either interface field name.
                ifaces = vm.get("interfaces") or vm.get("nics") or []
                if isinstance(ifaces, list):
                    for iface in ifaces:
                        # Skip malformed entries.
                        if not isinstance(iface, dict):
                            continue
                        # Normalise each MAC so it matches the hub's format.
                        mac = iface.get("mac") or iface.get("mac_address")
                        if mac:
                            macs.append(_norm_mac(mac))
                        # Collect the interface's IPs.
                        iface_ips = iface.get("ips") or iface.get("ip_addresses") or []
                        if isinstance(iface_ips, list):
                            ips.extend([str(ip) for ip in iface_ips if ip])
                # Fallback: top-level ips/mac fields some shapes carry.
                if not ips and vm.get("ips"):
                    ips = [str(ip) for ip in (vm.get("ips") or []) if ip]
                if not macs and vm.get("mac"):
                    macs.append(_norm_mac(vm.get("mac")))

                # Match by substring on names, IDs, IPs and MACs; the VMID must match exactly.
                matched = (
                    q in name.lower() or
                    q in hostname.lower() or
                    q == vmid_str or
                    q in uid.lower() or
                    q in cluster.lower() or
                    any(q in ip.lower() for ip in ips) or
                    any(q in m for m in macs)
                )
                if not matched:
                    continue
                # Pick primary/matching IP + MAC for the result contract.
                # Show the IP/MAC that matched, or the first one.
                first_ip = next((ip for ip in ips if q in ip.lower()), ips[0] if ips else "")
                first_mac = next((m for m in macs if q in m), macs[0] if macs else "")
                # Build the search result entry.
                results.append({
                    "source":    "pxmx",
                    "type":      vm.get("type", "vm"),
                    "id":        uid,
                    "unique_id": uid,
                    "vmid":      vm.get("vmid"),
                    "name":      name or hostname,
                    "hostname":  hostname,
                    "ip":        first_ip,
                    "mac":       first_mac,
                    "node":      vm.get("node", ""),
                    "cluster":   cluster,
                    "status":    vm.get("status", ""),
                    "tags":      vm.get("tags") or [],
                    "agent_id":  vm.get("agent_id", ""),
                })
            # Return the matches.
            return {"status": "SUCCESS", "results": results, "count": len(results)}
        except Exception as exc:  # never crash the spoke on a search
            return {"status": "ERROR", "message": str(exc), "results": []}

    # ── VM detail / actions ───────────────────────────────────────────────────

    async def _get_vm_info(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Resolve a single VM (ips/tags/pool + detail) or the fleet list.

        The Agent never had a GET_VM_INFO handler (it returned "Unknown command"),
        so this is a spoke-side implementation via RUN_COMMAND (#4), reusing the
        LIST_VMS builders. Two variants:

        - ``vm_id == "all"`` (or absent) → fleet list across connected agents
          (``{status:SUCCESS, vms:[...], cluster}``); used by the admin aggregate.
        - ``vm_id == "<cluster>/<node>/<vmid>"`` (or ``{vmid, node}``) → the single
          VM record (``{status:SUCCESS, <vm fields>}`` with ips/tags/pool); used by
          the VM detail page + VNC/VM-action ownership (fail-closed: an
          unattributable VM returns ERROR so the hub 403s).

        Single-VM is a TARGETED fetch (``/cluster/resources`` for the one VM +
        short-circuit pool lookup + that VM's interface annotation), not a full
        LIST_VMS — the detail/VNC-ownership path is frequent and must not annotate
        the whole fleet."""
        # Target VM: unique id, owning agent, node and VMID.
        unique_id = data.get("unique_id") or data.get("vm_id", "")
        agent_id = data.get("agent_id")
        node = data.get("node") or ""
        vmid = data.get("vmid")

        # "all" means the full fleet list.
        if unique_id == "all":
            return await self._all_vms_info()

        # Parse node/vmid from "<cluster>/<node>/<vmid>" when not supplied directly.
        if (not node or vmid in (None, "")) and "/" in unique_id:
            parts = unique_id.split("/")
            if len(parts) >= 3:
                cluster_part = parts[0]
                node = node or parts[1]
                vmid = parts[2]
                if not agent_id:
                    for aid, info in (self.control_plane.connected_agents or {}).items():
                        if info.get("cluster_name") == cluster_part:
                            agent_id = aid
                            break

        # Otherwise find the agent from the node, or use the first connected agent.
        if not agent_id and node:
            agent_id = self._agent_for_node(node)
        if not agent_id and self.control_plane and self.control_plane.connected_agents:
            agent_id = next(iter(self.control_plane.connected_agents))
        # No agent: fail.
        if not agent_id:
            return {"status": "ERROR", "message": f"Cannot resolve agent for '{unique_id}'"}

        # Fetch the single VM.
        return await self._single_vm_info(agent_id, node, vmid, unique_id)

    async def _all_vms_info(self) -> Dict[str, Any]:
        """Fleet VM list across all connected agents (``vm_id:'all'``). Concurrent
        per agent; an unreachable agent is skipped (not fatal)."""
        # No agents: empty list.
        if not self.control_plane or not self.control_plane.connected_agents:
            return {"status": "SUCCESS", "vms": [], "cluster": ""}
        # Fetch every agent's VMs concurrently.
        aids = list(self.control_plane.connected_agents)
        results = await asyncio.gather(
            *[self._vms_from_agent(a) for a in aids], return_exceptions=True)
        # Merge results, skipping unreachable or failing agents.
        all_vms: List[Dict[str, Any]] = []
        cluster = ""
        for aid, res in zip(aids, results):
            if isinstance(res, Exception) or not isinstance(res, dict):
                continue
            if res.get("status") == "ERROR":
                continue
            # Use the first cluster name seen; tag each VM with its agent.
            cluster = cluster or res.get("cluster", "")
            for vm in res.get("vms", []):
                all_vms.append({**vm, "agent_id": aid})
        return {"status": "SUCCESS", "vms": all_vms, "cluster": cluster}

    async def _single_vm_info(self, agent_id: str, node: str, vmid: Any,
                              unique_id: str) -> Dict[str, Any]:
        """Targeted single-VM fetch: /cluster/resources for the one VM (type,
        status, tags, cpu, mem) + a short-circuit pool lookup + that VM's
        interface annotation. Falls back to per-node /qemu+/lxc if the VM isn't
        in /cluster/resources."""
        # This agent's cluster name.
        info = (self.control_plane.connected_agents or {}).get(agent_id, {}) \
            if self.control_plane else {}
        cluster = info.get("cluster_name", agent_id)

        async def _send(cmd: str, timeout: float = 12.0):
            """Run a shell command on the agent via RUN_COMMAND and return its reply."""
            # Wrap the command in a RUN_COMMAND request.
            return await self.control_plane.send_to_agent(
                "RUN_COMMAND",
                {"command": cmd, "allow_shell": True, "timeout": timeout},
                agent_id=agent_id, timeout=15.0)

        # Read the pool listing first; this also checks the agent is reachable.
        probe = await _send(pve_cmd_builder.list_pools_cmd())
        if isinstance(probe, dict) and probe.get("status") == "ERROR":
            return {"status": "ERROR",
                    "message": probe.get("message", f"agent {agent_id} unreachable")}

        # Any failure is logged and returned as an error.
        try:
            # Which pool the VM belongs to (may be empty).
            pool = await self._pool_for_vmid(agent_id, _send, probe, vmid)

            def _match(v):
                """True if ``v`` is the requested VM (and on the requested node, if one was given).
                """
                # Compare VMIDs as strings; check the node only when specified.
                return str(v.get("vmid")) == str(vmid) and (not node or v.get("node") == node)

            # Primary: /cluster/resources.
            r = await _send(pve_cmd_builder.cluster_resources_cmd())
            vms = pve_cmd_builder.parse_cluster_resource_vms(r, cluster, {})
            vm = next((v for v in vms if _match(v)), None)

            # Fallback: per-node /qemu + /lxc (a VM missing from /cluster/resources).
            if vm is None and node:
                for kind, cmd in (("qemu", pve_cmd_builder.node_qemu_cmd(node)),
                                  ("lxc", pve_cmd_builder.node_lxc_cmd(node))):
                    rr = await _send(cmd)
                    vms2 = pve_cmd_builder.parse_node_vm_list(rr, node, kind, cluster, {})
                    vm = next((v for v in vms2 if _match(v)), None)
                    if vm is not None:
                        break

            # Not found anywhere: fail.
            if vm is None:
                return {"status": "ERROR",
                        "message": f"VM {unique_id} not found on agent {agent_id}"}

            # Add the pool and the network interfaces.
            if pool:
                vm["pool"] = pool
            await self._annotate_vm_interfaces(agent_id, [vm], _send)
            # The VM record carries its own ``status`` (running/stopped); rename it
            # to ``vm_status`` so it doesn't clobber the envelope ``status:SUCCESS``
            # the hub checks (pxmx.py:208) — ips/tags/pool stay top-level for the
            # fail-closed ownership probe (pxmx_vm.py:43).
            vm["vm_status"] = vm.pop("status")
            return {"status": "SUCCESS", **vm}
        # Unexpected error: log and report it.
        except Exception as e:
            logger.warning("pxmx GET_VM_INFO %s failed: %s", unique_id, e)
            return {"status": "ERROR", "message": str(e)}

    async def _pool_for_vmid(self, agent_id: str, _send, probe, vmid: Any) -> str:
        """Short-circuit: the first poolid whose members contain ``vmid``. Reuses
        the ``/pools`` probe (no extra round-trip); fetches ``/pools/{pid}`` detail
        only for pools whose listing didn't include members inline, stopping at the
        first hit. ``""`` on any failure (best-effort — pool isn't a hard gate)."""
        # Any failure returns "" (pool is optional).
        try:
            # Walk the pools from the listing.
            listing = pve_cmd_builder.parse_pools_listing_for_members(probe)
            for p in listing:
                # Fetch members only for pools whose listing didn't include them.
                members = p.get("members")
                if members is None:
                    detail = await _send(pve_cmd_builder.pool_detail_cmd(p["poolid"]))
                    members = pve_cmd_builder.pool_detail_members(detail)
                # Return the first pool that contains the VM.
                for m in (members if isinstance(members, list) else []):
                    if isinstance(m, dict) and str(m.get("vmid")) == str(vmid):
                        return p["poolid"]
            # Not in any pool.
            return ""
        except Exception as e:  # best-effort
            logger.debug("pxmx pool-for-vmid %s unavailable: %s", agent_id, e)
            return ""

    def _agent_for_node(self, node: str) -> Optional[str]:
        """Resolve the agent_id whose ``nodes`` list contains ``node``. Falls
        back to the first connected agent when none matches (single-node /
        standalone). Used by PXMX_LIST_ISOS / PXMX_LIST_STORAGES /
        PXMX_CREATE_VM which are node-scoped but routed via agent_id.

        The agent RUNNING ON ``node`` (hostname, short-name, case-insensitive)
        wins over the membership match: every agent in a cluster lists every
        member in ``nodes``, so node-local commands (PXMX_DRIVE_HEALTH runs
        smartctl on its own host) would otherwise all land on one agent."""
        # No control plane or no agents: nothing to resolve.
        if not self.control_plane:
            return None
        agents = self.control_plane.connected_agents or {}
        if not agents:
            return None
        # Match by node name when given.
        if node:
            # Compare on the short hostname (before the first dot).
            node_l = node.lower()
            short_node = node_l.split(".")[0]
            # First choice: the agent running on that host.
            for aid, info in agents.items():
                if str(info.get("hostname") or "").lower().split(".")[0] == short_node:
                    return aid
            for aid, info in agents.items():
                # ``nodes`` entries are dicts (e.g. {"node": "node01", ...}),
                # one per cluster member as reported by /cluster/resources —
                # not plain strings. str()-ing the dict itself never matched
                # ``node_l``, so every lookup silently fell through to the
                # "first connected agent" fallback below.
                names = [str(n.get("node") if isinstance(n, dict) else n).lower()
                         for n in (info.get("nodes") or [])]
                # Second choice: an agent whose cluster includes that node.
                if node_l in names:
                    return aid
        # Fallback: the first connected agent.
        return next(iter(agents))

    def _resolve_agent_for_vm(self, data: Dict[str, Any]) -> Optional[str]:
        """Resolve the agent_id for a VM command: explicit ``agent_id`` → the
        ``unique_id`` cluster prefix → fall back to the first connected agent.
        Returns ``None`` when no agent is connected."""
        # Explicit agent id, or the agent whose cluster matches the unique_id prefix.
        agent_id = data.get("agent_id")
        unique_id = data.get("unique_id", "")
        if not agent_id and "/" in unique_id and self.control_plane:
            cluster = unique_id.split("/")[0]
            for aid, info in (self.control_plane.connected_agents or {}).items():
                if info.get("cluster_name") == cluster:
                    agent_id = aid
                    break
        # Otherwise use the first connected agent (None if there are none).
        if not agent_id:
            if not self.control_plane or not self.control_plane.connected_agents:
                return None
            agent_id = next(iter(self.control_plane.connected_agents))
        return agent_id


    async def _vm_action_one(self, agent_id: str, item: Dict[str, Any],
                             action: str) -> Dict[str, Any]:
        """One VM action via RUN_COMMAND. Returns a bulk-row-shaped dict:
        ``{vmid, ok: True, ...action-result}`` or ``{vmid, ok: False, error}``.
        Used by both the single PXMX_VM_ACTION (one item) and the bulk path."""
        # Item details: VMID, guest type, and optional snapshot/backup options.
        vmid = item.get("vmid")
        kind = (item.get("type") or "").lower()
        snapshot_name = item.get("snapshot_name")
        backup_opts = item.get("backup") or {}
        # Any failure becomes an error row for this VM.
        try:
            # A VMID is required.
            if vmid is None:
                raise pve_cmd_builder.PveCmdError("vmid is required")
            vid = int(vmid)

            async def _send(cmd: str, timeout: float = 30.0):
                """
                Run a shell command on the agent via RUN_COMMAND (relay timeout slightly longer than
                the command's).
                """
                # Wrap the command in a RUN_COMMAND request.
                return await self.control_plane.send_to_agent(
                    "RUN_COMMAND",
                    {"command": cmd, "allow_shell": True, "timeout": timeout},
                    agent_id=agent_id, timeout=timeout + 3.0)

            # Resolve kind if the hub didn't pass it (one probe round-trip).
            if kind not in ("qemu", "lxc"):
                kind = pve_cmd_builder.kind_from_probe(
                    await _send(pve_cmd_builder.detect_kind_cmd(vid), timeout=10.0))

            # Normalised action name and the VM's node.
            act = (action or "").lower()
            node = str(item.get("node") or "").strip()
            if act == "snapshot" and node:
                # Cluster API on the VM's node: the agent may sit on another node.
                cmd = pve_cmd_builder.snapshot_cmd(node, vid, kind, snapshot_name)
                r = await _send(cmd, timeout=300.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                return {"ok": True, "vmid": vid, "action": act, "kind": kind,
                        "snapshot": snapshot_name or pve_cmd_builder.default_snapshot_name()}
            # Simple qm/pct actions: run them and check the exit code.
            if act in ("start", "stop", "snapshot"):
                cmd = pve_cmd_builder.vm_action_cmd(vid, act, kind, snapshot_name)
                r = await _send(cmd, timeout=30.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                row: Dict[str, Any] = {"vmid": vid, "action": act, "kind": kind}
                if act == "snapshot":
                    row["snapshot"] = snapshot_name or pve_cmd_builder.default_snapshot_name()
                return {"ok": True, **row}
            # List snapshots through the cluster API (needs the node).
            if act == "list_snapshots":
                if not node:
                    raise pve_cmd_builder.PveCmdError("list_snapshots: node is required")
                r = await _send(pve_cmd_builder.list_snapshots_cmd(node, vid, kind), timeout=30.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                return {"ok": True, "vmid": vid, "action": act, "kind": kind,
                        "snapshots": pve_cmd_builder.parse_snapshots(r)}
            # Delete a named snapshot.
            if act == "delete_snapshot":
                if not snapshot_name:
                    raise pve_cmd_builder.PveCmdError("delete_snapshot: snapshot_name is required")
                r = await _send(pve_cmd_builder.delete_snapshot_cmd(vid, kind, snapshot_name, node),
                                timeout=300.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                # A delete can exit 0 yet leave the snapshot behind (a locked
                # guest, a half-finished task). Re-list and report whether it is
                # actually gone, so the hub can schedule a recovery instead of
                # believing a false success.
                deleted = True
                if node:
                    lr = await _send(pve_cmd_builder.list_snapshots_cmd(node, vid, kind),
                                     timeout=30.0)
                    if pve_cmd_builder.runner_ok(lr):
                        deleted = snapshot_name not in {
                            str(s.get("name"))
                            for s in pve_cmd_builder.parse_snapshots(lr)}
                return {"ok": True, "vmid": vid, "action": act, "kind": kind,
                        "snapshot": snapshot_name, "deleted": deleted}
            # Recovery for a delete that did not stick: unlock the guest, then
            # force the delete. LOCAL qm/pct — the hub routes this to the agent
            # on the VM's own node, where the guest is visible.
            if act == "recover_snapshot":
                if not snapshot_name:
                    raise pve_cmd_builder.PveCmdError(
                        "recover_snapshot: snapshot_name is required")
                r = await _send(_recover_snapshot_cmd(vid, kind, snapshot_name),
                                timeout=300.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                deleted = True
                if node:
                    lr = await _send(pve_cmd_builder.list_snapshots_cmd(node, vid, kind),
                                     timeout=30.0)
                    if pve_cmd_builder.runner_ok(lr):
                        deleted = snapshot_name not in {
                            str(s.get("name"))
                            for s in pve_cmd_builder.parse_snapshots(lr)}
                return {"ok": True, "vmid": vid, "action": act, "kind": kind,
                        "snapshot": snapshot_name, "deleted": deleted}
            if act in ("reboot", "restart"):
                # Foreground (qm reset is a fast hardware reset) + rc check, so a
                # failed reset (e.g. VM not running) surfaces as an error instead
                # of a silent false-success toast. Previously this was fire-and-
                # forget (backgrounded, output discarded) — RUN_COMMAND returned
                # rc=0 for launching the job and the hub toasted success even
                # when qm reset never ran.
                r = await _send(pve_cmd_builder.vm_reboot_cmd(vid, kind), timeout=30.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                return {"ok": True, "vmid": vid, "action": "reboot", "kind": kind,
                        "method": "reset" if kind == "qemu" else "reboot",
                        "started": True}
            # Backup: needs a configured storage that exists on this host.
            if act == "backup":
                storage = str((backup_opts or {}).get("storage") or "").strip()
                if not storage:
                    raise pve_cmd_builder.PveCmdError(
                        "backup: no storage configured — set one in Setup → Hypervisors")
                r = await _send(pve_cmd_builder.pvesm_status_cmd(storage), timeout=15.0)
                if not pve_cmd_builder.storage_present(r, storage):
                    raise pve_cmd_builder.PveCmdError(
                        f"backup: storage '{storage}' not found on this host")
                # Backup mode (default snapshot) and how many backups to keep.
                mode = pve_cmd_builder.normalize_backup_mode(
                    (backup_opts or {}).get("mode") or "snapshot")
                try:
                    keep = int((backup_opts or {}).get("keep") or 0)
                except (TypeError, ValueError):
                    keep = 0
                # Start vzdump in the background and report that it started.
                await _send(pve_cmd_builder.vzdump_cmd(vid, storage, mode, keep),
                            timeout=15.0)
                return {"ok": True, "vmid": vid, "action": "backup",
                        "storage": storage, "mode": mode, "keep": keep,
                        "kind": kind, "started": True}
            if act in ("destroy", "delete"):
                # Irreversible delete — the RUN_COMMAND twin of the Agent's typed
                # destroy handler (agent/src/pve_cmds.py). The #4 migration moved
                # every action here but DROPPED destroy, so the Hypervisors view's
                # Delete button (single and bulk) failed for every VM with
                # "unknown vm action: destroy" and no VM was ever removed.
                # `qm/pct destroy` FAILS on a running guest, so stop FIRST
                # (best-effort — a "not running" error on an already-stopped
                # guest is expected and ignored), then destroy --purge so the
                # disks and backup-job membership go too, not just the config.
                # Authorized + delete-protection-checked at the hub.
                await _send(pve_cmd_builder.vm_action_cmd(vid, "stop", kind),
                            timeout=60.0)
                r = await _send(_vm_destroy_cmd(vid, kind), timeout=120.0)
                if not pve_cmd_builder.runner_ok(r):
                    raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))
                return {"ok": True, "vmid": vid, "action": "destroy",
                        "kind": kind, "purged": True}
            # Anything else is an unknown action.
            raise pve_cmd_builder.PveCmdError(f"unknown vm action: {action}")
        # Expected failures become a clean error row.
        except pve_cmd_builder.PveCmdError as e:
            return {"vmid": vmid, "ok": False, "error": str(e)}
        # Unexpected failures are logged too.
        except Exception as e:  # noqa: BLE001 - one VM must not sink the bulk
            logger.warning("pxmx VM_ACTION agent %s vmid=%s: %s", agent_id, vmid, e)
            return {"vmid": vmid, "ok": False, "error": str(e)}

    async def _vm_action_via_agent(self, agent_id: str,
                                   data: Dict[str, Any]) -> Dict[str, Any]:
        """Single PXMX_VM_ACTION via RUN_COMMAND. Wraps :meth:`_vm_action_one`
        and maps the row to the SUCCESS/ERROR envelope the typed handler sent."""
        # Run the single action and convert the row to a SUCCESS/ERROR response.
        row = await self._vm_action_one(agent_id, data, data.get("action"))
        if row.get("ok"):
            return {"status": "SUCCESS", **{k: v for k, v in row.items() if k != "ok"}}
        return {"status": "ERROR", "message": row.get("error", "vm action failed")}

    async def _route_vm_bulk(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Group a bulk VM action by owning agent (unique_id → cluster → agent)
        and run each item via RUN_COMMAND CONCURRENTLY per agent (6-semaphore,
        mirroring the Agent's ``_bulk_one``; send_to_agent multiplexes in-flight
        requests per agent). Merges the per-item rows; one VM's failure never
        sinks the rest."""
        # Valid items, the action, and the connected agents.
        items = [it for it in (data.get("items") or []) if isinstance(it, dict)]
        action = data.get("action")
        agents = (self.control_plane.connected_agents if self.control_plane else None) or {}
        if not agents:
            return {"status": "ERROR", "message": "No agents connected"}
        # Map each cluster name to its first agent.
        cluster_to_agent: Dict[str, str] = {}
        for aid, info in agents.items():
            cn = info.get("cluster_name")
            if cn and cn not in cluster_to_agent:
                cluster_to_agent[cn] = aid
        # Group items by owning agent (explicit id, cluster prefix, or the default agent).
        default_agent = next(iter(agents))
        groups: Dict[str, list] = {}
        for it in items:
            uid = it.get("unique_id", "") or ""
            aid = it.get("agent_id")
            if not aid and "/" in uid:
                aid = cluster_to_agent.get(uid.split("/")[0])
            groups.setdefault(aid or default_agent, []).append(it)

        # Per-agent groups run in PARALLEL (asyncio.gather across agents — one
        # slow node no longer serializes the fleet's bulk action); within each
        # agent, items run CONCURRENTLY under that agent's own 6-semaphore
        # (mirroring the Agent's _bulk_one; send_to_agent multiplexes in-flight
        # requests per agent). _vm_action_one returns an error row instead of
        # raising, so one VM's failure never sinks the rest.
        async def _bulk_agent(aid, grp) -> list:
            """Run one agent's items concurrently (at most 6 at a time) and return their rows."""
            # Per-agent concurrency limit.
            sem = asyncio.Semaphore(6)

            async def _run_one(it):
                """Run one item under the agent's concurrency limit."""
                # Wait for a free slot, then run the action.
                async with sem:
                    return await self._vm_action_one(aid, it, action)

            # Run all items for this agent.
            return list(await asyncio.gather(*[_run_one(it) for it in grp]))

        # Run all agents in parallel and merge their rows.
        merged: list = []
        for rows in await asyncio.gather(
                *[_bulk_agent(aid, grp) for aid, grp in groups.items()]):
            merged.extend(rows)
        return {"status": "SUCCESS", "results": merged}

    async def _next_free_vmid_via_agent(self, _send) -> int:
        """Next free VMID via RUN_COMMAND: atomic ``/cluster/nextid`` first; on
        any failure fall back to ``max(qm list ∪ pct list)+1`` (two round-trips).
        Mirrors the Agent's ``next_free_vmid``."""
        # Try the atomic /cluster/nextid first.
        vid = pve_cmd_builder.parse_next_free_vmid(
            await _send(pve_cmd_builder.next_free_vmid_cmd(), timeout=15.0))
        if vid is not None:
            return vid
        # Fallback: collect every VMID in use from qm and pct lists.
        used: list = []
        for c in (pve_cmd_builder.qm_list_cmd(), pve_cmd_builder.pct_list_cmd()):
            try:
                used.extend(pve_cmd_builder.parse_vmids_from_list(
                    await _send(c, timeout=20.0)))
            except Exception as e:  # noqa: BLE001 - best-effort fallback source
                logger.debug("pxmx nextid fallback %s: %s", c, e)
        # Next number after the highest in use.
        return pve_cmd_builder.next_free_vmid_fallback(used)

    async def _clone_vm_via_agent(self, agent_id: str,
                                  data: Dict[str, Any]) -> Dict[str, Any]:
        """PXMX_CLONE_VM via RUN_COMMAND. Resolves template vmid/node/kind (from
        ``template_unique_id`` ``<cluster>/<node>/<vmid>`` or explicit fields),
        auto-assigns a free VMID (atomic /cluster/nextid), clones, inherits the
        template's tags + appends the tenant labels (best-effort), and stamps the
        new VM's tags. Mirrors the Agent's PXMX_CLONE_VM handler."""
        # This agent's cluster name.
        cluster = ((self.control_plane.connected_agents or {}).get(agent_id, {})
                   .get("cluster_name", agent_id)) if self.control_plane else agent_id

        async def _send(cmd: str, timeout: float = 600.0):
            """Run a shell command on the agent via RUN_COMMAND (default 10 minutes, for clones)."""
            # Wrap the command in a RUN_COMMAND request.
            return await self.control_plane.send_to_agent(
                "RUN_COMMAND",
                {"command": cmd, "allow_shell": True, "timeout": timeout},
                agent_id=agent_id, timeout=timeout + 5.0)

        # Expected errors become ERROR responses; unexpected ones are also logged.
        try:
            # Template node and VMID from its unique_id, or from explicit fields.
            tuid = data.get("template_unique_id") or data.get("unique_id") or ""
            if tuid and "/" in tuid:
                parts = tuid.split("/")
                node = parts[-2] if len(parts) >= 3 else ""
                template_vmid = parts[-1]
            else:
                node = data.get("node") or ""
                template_vmid = data.get("template_vmid")
            # A template and a name are required.
            if template_vmid is None:
                raise pve_cmd_builder.PveCmdError(
                    "template_vmid or template_unique_id required")
            name = (data.get("name") or "").strip()
            if not name:
                raise pve_cmd_builder.PveCmdError("name is required")
            # Detect the guest type if not given.
            kind = (data.get("type") or "").lower()
            if kind not in ("qemu", "lxc"):
                kind = pve_cmd_builder.kind_from_probe(
                    await _send(pve_cmd_builder.detect_kind_cmd(template_vmid),
                                timeout=10.0))
            # Pick a free VMID if none was given.
            new_vmid = data.get("new_vmid")
            if new_vmid is None:
                new_vmid = await self._next_free_vmid_via_agent(_send)
            # Optional pool and the tenant tags to add.
            pool = (data.get("pool") or "").strip() or None
            ttags_in = data.get("tenant_tags") or (
                [data.get("tenant_tag")] if data.get("tenant_tag") else [])
            tenant_tags = [str(t).strip() for t in ttags_in if str(t).strip()]

            # Clone the template → new VMID (full clone so the new VM has its own
            # disk). Can take minutes for a large template → 600s window.
            r = await _send(pve_cmd_builder.clone_cmd(
                template_vmid, new_vmid, name, kind, pool=pool), timeout=600.0)
            if not pve_cmd_builder.runner_ok(r):
                raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))

            # Inherit the template's tags + append the tenant labels (dedup,
            # case-insensitive). Best-effort: a tag failure doesn't undo the clone.
            tags: list = []
            try:
                cfg = await _send(pve_cmd_builder.vm_config_cmd(
                    node, template_vmid, kind), timeout=15.0)
                tags = pve_cmd_builder.parse_config_tags(cfg)
            except Exception as e:  # noqa: BLE001
                logger.debug("clone: template tags %s/%s: %s", node, template_vmid, e)
            # Add each tenant tag that isn't already present (case-insensitive).
            lower_tags = {t.lower() for t in tags}
            for tt in tenant_tags:
                if tt.lower() not in lower_tags:
                    tags.append(tt)
                    lower_tags.add(tt.lower())
            # Write the combined tags to the new VM; failures are only logged.
            if tags:
                try:
                    r2 = await _send(pve_cmd_builder.set_tags_cmd(
                        new_vmid, kind, tags), timeout=30.0)
                    if not pve_cmd_builder.runner_ok(r2):
                        logger.warning("clone: tag set failed for new VM %s: %s",
                                       new_vmid, pve_cmd_builder.runner_err(r2))
                except Exception as e:  # noqa: BLE001
                    logger.warning("clone: tag set failed for new VM %s: %s", new_vmid, e)

            # Report the new VM.
            return {"status": "SUCCESS",
                    "unique_id": f"{cluster}/{node}/{new_vmid}",
                    "cluster": cluster, "node": node, "vmid": int(new_vmid),
                    "name": name, "type": kind, "pool": pool or "",
                    "template_vmid": int(template_vmid), "tags": tags}
        except pve_cmd_builder.PveCmdError as e:
            return {"status": "ERROR", "message": str(e)}
        except Exception as e:  # noqa: BLE001
            logger.exception("pxmx PXMX_CLONE_VM agent %s failed", agent_id)
            return {"status": "ERROR", "message": str(e)}

    async def _create_vm_via_agent(self, agent_id: str,
                                   data: Dict[str, Any]) -> Dict[str, Any]:
        """PXMX_CREATE_VM via RUN_COMMAND. Creates a stopped qemu VM from an ISO
        via ``pvesh create /nodes/<node>/qemu`` (cluster-wide), auto-assigns a
        free VMID (atomic /cluster/nextid), and tags it with the acting tenant's
        labels. Mirrors the Agent's PXMX_CREATE_VM handler."""
        # This agent's cluster name.
        cluster = ((self.control_plane.connected_agents or {}).get(agent_id, {})
                   .get("cluster_name", agent_id)) if self.control_plane else agent_id

        async def _send(cmd: str, timeout: float = 120.0):
            """Run a shell command on the agent via RUN_COMMAND (default 2 minutes)."""
            # Wrap the command in a RUN_COMMAND request.
            return await self.control_plane.send_to_agent(
                "RUN_COMMAND",
                {"command": cmd, "allow_shell": True, "timeout": timeout},
                agent_id=agent_id, timeout=timeout + 5.0)

        # Expected errors become ERROR responses; unexpected ones are also logged.
        try:
            # Node, name and ISO are required.
            node = (data.get("node") or "").strip()
            if not node:
                raise pve_cmd_builder.PveCmdError("node is required")
            name = (data.get("name") or "").strip()
            if not name:
                raise pve_cmd_builder.PveCmdError("name is required")
            volid = (data.get("volid") or "").strip()
            if not volid:
                raise pve_cmd_builder.PveCmdError("volid (ISO) is required")
            # Pick a free VMID if none was given.
            new_vmid = data.get("new_vmid")
            if new_vmid is None:
                new_vmid = await self._next_free_vmid_via_agent(_send)
            # Tenant tags, as a ";"-joined string for Proxmox.
            ttags_in = data.get("tenant_tags") or (
                [data.get("tenant_tag")] if data.get("tenant_tag") else [])
            tenant_tags = [str(t).strip() for t in ttags_in if str(t).strip()]
            tags_joined = ";".join(tenant_tags)
            # VM sizing with defaults: 2 GiB RAM, 2 cores, 32 GB disk on local-lvm, NIC on vmbr0.
            pool = (data.get("pool") or "").strip() or None
            memory_mb = int(data.get("memory_mb") or 2048)
            cores = int(data.get("cores") or 2)
            disk_storage = (data.get("disk_storage") or "").strip() or "local-lvm"
            disk_gb = int(data.get("disk_gb") or 32)
            bridge = (data.get("bridge") or "vmbr0").strip() or "vmbr0"

            # pvesh create arguments for a Linux VM booting from the ISO.
            args = ["--vmid", str(new_vmid), "--name", name, "--cdrom", volid,
                    "--memory", str(memory_mb), "--cores", str(cores),
                    "--scsi0", f"{disk_storage}:{disk_gb}",
                    "--net0", f"virtio,bridge={bridge}", "--ostype", "l26"]
            # Optional pool and tags.
            if pool:
                args += ["--pool", pool]
            if tags_joined:
                args += ["--tags", tags_joined]
            # Create the VM and check the result.
            r = await _send(pve_cmd_builder.pvesh_create_cmd(
                f"/nodes/{node}/qemu", args), timeout=120.0)
            if not pve_cmd_builder.runner_ok(r):
                raise pve_cmd_builder.PveCmdError(pve_cmd_builder.runner_err(r))

            # Report the new VM.
            return {"status": "SUCCESS",
                    "unique_id": f"{cluster}/{node}/{new_vmid}",
                    "cluster": cluster, "node": node, "vmid": int(new_vmid),
                    "name": name, "type": "qemu", "pool": pool or "",
                    "tags": tenant_tags}
        except pve_cmd_builder.PveCmdError as e:
            return {"status": "ERROR", "message": str(e)}
        except Exception as e:  # noqa: BLE001
            logger.exception("pxmx PXMX_CREATE_VM agent %s failed", agent_id)
            return {"status": "ERROR", "message": str(e)}

    # ── Status / version ──────────────────────────────────────────────────────

    async def get_status(self) -> Dict[str, Any]:
        """Return spoke health — agent count, total VMs across agents, and a HEALTHY/NO_AGENTS status."""
        # Connected agents and the total VMs they report.
        agent_count = len(self.control_plane.connected_agents) if self.control_plane else 0
        total_vms   = sum(len(info.get("vms", [])) for info in
                          (self.control_plane.connected_agents.values() if self.control_plane else []))
        # Status summary for the hub.
        return {
            "spoke_id":    self.spoke_id,
            "module":      "proxmox",
            "agent_count": agent_count,
            "total_vms":   total_vms,
            "status":      "HEALTHY" if agent_count > 0 else "NO_AGENTS",
        }

    def get_version(self) -> str:
        """Return the pxmx spoke version from the VERSION file, or ``"unknown"``."""
        # Path is only needed here.
        from pathlib import Path
        # Read the VERSION file at the repo root.
        try:
            return (Path(__file__).parent.parent / "VERSION").read_text().strip()
        except Exception:
            return "unknown"

    def get_local_commit(self) -> str:
        """Best-effort ``git rev-parse HEAD`` at the repo root (same directory
        as the VERSION file in get_version()). '' if this isn't a git
        checkout or git isn't available — never raises. Process-lifetime
        cached: the commit only changes on a restart-triggering update."""
        # Return the cached value if we already looked it up.
        cached = getattr(self, "_local_commit_cache", None)
        if cached is not None:
            return cached
        # Only needed here.
        from pathlib import Path
        import subprocess
        # Ask git for the current commit; any failure leaves it empty.
        sha = ""
        try:
            repo_root = Path(__file__).parent.parent
            out = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode == 0:
                sha = out.stdout.strip()
        except Exception:
            pass
        # Cache and return it.
        self._local_commit_cache = sha
        return sha
