# pxmx — Proxmox VE Spoke (Lab Manager Module)

`pxmx` is the Lab Manager module for Proxmox VE hypervisors. It connects Proxmox VE clusters and standalone nodes to the Lab Manager (LM) unified control plane, enabling complete hypervisor telemetry, virtual machine and LXC container lifecycle operations, direct-attached drive health monitoring, and client-simulation automation without opening the native Proxmox web interface.

---

## Repository layout

| Path | What it holds |
| :--- | :--- |
| `.claude/` | Fleet-owned skills, synced from lm; edit them in lm. |
| `.github/` | CI (`workflows/ci.yml`), the thin `promote`/`backmerge` callers, promotion scripts and fleet-owned agents. |
| `agent/` | The agent that runs on each Proxmox node: source, installer and network watchdog. |
| `docs/` | This module's docs (copies of the canonical pages in `lm/docs`). |
| `src/` | The spoke's Python source (entry point, engine, control plane). |
| `tests/` | pytest suite; CI runs it in the `test` job. |
| `AGENTS.md` | Orientation for people and AI agents; the fleet rules block is synced from lm. |
| `ARCHITECTURE.md` | How the spoke and node agents fit together. |
| `install_pxmx.sh` | Installer (idempotent; safe to re-run). |
| `pxmx.Dockerfile` | Container build. |
| `pytest.ini` | pytest settings. |
| `README.md` | This file. |
| `requirements-test.txt` | Extra test-only dependencies. |
| `requirements.txt` | Runtime Python dependencies. |
| `uninstall_pxmx.sh` | Uninstaller. |
| `VERSION` | Bot-owned version; promotion bumps it. Never edit by hand. |

## Architecture

`pxmx` operates on a two-tier coordinator and agent topology:

```
┌─────────────────┐             WebSocket / TLS (:443)             ┌─────────────────┐
│     LM Hub      │ ◄────────────────────────────────────────────► │   pxmx Spoke    │
│  Control Plane  │                                                │  (Coordinator)  │
└─────────────────┘                                                └────────┬────────┘
                                                                            │
                                                WebSocket / TLS (:443 / :8443)
                                                                            │
                                                       ┌────────────────────┴────────────────────┐
                                                       ▼                                         ▼
                                            ┌─────────────────────┐                   ┌─────────────────────┐
                                            │  pxmx Host Agent    │                   │  pxmx Host Agent    │
                                            │   (Proxmox Node 1)  │                   │   (Proxmox Node 2)  │
                                            └──────────┬──────────┘                   └──────────┬──────────┘
                                                       │                                         │
                                            ┌──────────┴──────────┐                   ┌──────────┴──────────┐
                                            │ Direct Drive Health │                   │ Direct Drive Health │
                                            │ (smartctl / ssacli) │                   │ (smartctl / ssacli) │
                                            └─────────────────────┘                   └─────────────────────┘
```

1. **Spoke Coordinator (`src/proxmox_spoke.py`, `src/control_plane.py`):**
   - Establishes an outbound TLS WebSocket dial to the LM Hub control plane (`/ws/spoke` on port 443).
   - Serves as the agent listener (`/ws/agent`), fanning out commands and aggregating telemetry across multiple physical Proxmox VE hosts.
   - Manages canonical VM addressing using `<cluster_name>/<node>/<vmid>`.
   - Manages console sessions (VNC and interactive host shells) between browser clients and node agents.

2. **Node-Agent Communication (`agent/src/agent.py`):**
   - Runs as a systemd service (`lm-pxmx-agent.service`) directly on each Proxmox VE host as root.
   - Dials the Spoke coordinator over an authenticated WebSocket link (`/ws/agent`), using HMAC message signing (`agent/src/security_utils.py`).
   - Executes hypervisor-native CLI operations (`qm`, `pct`, `pvesh`, `vzdump`, `pvenode`).
   - Runs background watchdogs, guest agent monitors, and client-simulation auto-provisioning pipelines.

3. **Direct-Attached Drive Health Pipeline (`agent/src/drive_health.py`):**
   - Automatically probes local storage devices across SATA, SAS, and NVMe interfaces using `smartctl`.
   - Detects HPE ProLiant platforms and Smart Array RAID controllers via DMI/sysfs inspection (`/sys/class/dmi/id/sys_vendor`, `/sys/bus/pci/drivers/smartpqi`, `/sys/bus/pci/drivers/hpsa`), supporting dynamic installation of `hpssacli`/`ssacli`.
   - Collects critical drive health indicators: SSD wear leveling percentage, NVMe endurance / spare block depletion, reallocated sectors, power-on hours, and operating temperatures.
   - Normalizes telemetry into structured status assessments (`healthy`, `warning`, `critical`) with alert thresholds.

---

## Features

- **Node Telemetry & Metrics:** Real-time collection of CPU utilization (1m, 5m, 15m load averages), total and allocated memory, swap pressure, storage pool capacities, kernel versions, and PVE platform versions.
- **VM & Container Lifecycle:** Full lifecycle management for QEMU virtual machines and LXC containers: start, stop, reboot, snapshot create/rollback/delete, clone, destroy, and cross-tenant re-tagging.
- **Bulk Lifecycle Operations:** Concurrent execution of power and snapshot commands across multiple VMs per node with semaphore concurrency limits.
- **Storage Pool Visibility:** Real-time visibility into local and shared storage pools (`local`, `local-lvm`, `local-zfs`, NFS, Ceph), backup-capable destinations, and ISO repositories.
- **Drive Health Monitoring:** Host-level disk telemetry covering SMART data, wear-leveling percentages, NVMe percentage used, HPE Smart Array logical/physical drives, and proactive threshold alerts.
- **Remote Web Consoles:** Interactive noVNC graphical displays and web-based terminal PTY shells routed through the spoke-agent relay with ticket authentication.
- **Certificate Distribution:** Unattended distribution and application of Let's Encrypt TLS certificates issued by the LM Hub directly to `pveproxy` via `pvenode cert set`.
- **Client-Simulation Automation:** Built-in auto-provisioning brain managing USB dongle tracking, multi-tier resource gates, template unlocking, and automated VM provisioning.

---

## Spoke Commands Reference Table

Commands routed and processed by `src/proxmox_spoke.py`:

| Command | Direction / Scope | Description |
| :--- | :--- | :--- |
| `GET_VERSION` | Hub → Spoke | Returns spoke module version and local git commit SHA. |
| `UPDATE_CONFIG` | Hub → Spoke / Agents | Updates spoke configuration and broadcasts new settings to connected agents. |
| `PXMX_RETAG_TENANT` | Hub → Spoke → Agents | Cross-tenant migration: re-tags VMs with `old_tag` to `new_tag` across all nodes. |
| `SET_AGENT_CONFIG` | Hub → Spoke → Agent | Pushes and persists configuration for a designated agent. |
| `GET_AGENTS` | Hub → Spoke | Returns registry of connected and pending agents with node/VM summary counts. |
| `SPOKE_RELAY` | Hub → Spoke → Agent | Relays control commands (`APPROVAL_SUCCESS`, `REVOKE_AGENT`, generic commands) to target agent. |
| `GET_NODE_STATS` | Hub → Spoke → Agents | Aggregates CPU, memory, and storage metrics across specified or all connected nodes. |
| `PXMX_LIST_VMS` | Hub → Spoke → Agents | Aggregates full virtual machine and container inventory from all connected agents. |
| `GET_VM_LIST` / `AGENT_GET_VM_LIST` | Hub → Spoke → Agents | Aliases for `PXMX_LIST_VMS`. |
| `SEARCH_VMS` | Hub → Spoke | Searches VMs across clusters by name, VMID, IP, or MAC with tenant-scoping enforcement. |
| `GET_VM_INFO` | Hub → Spoke → Agent | Fetches detailed configuration and runtime status for a specific VM. |
| `PXMX_VM_ACTION` | Hub → Spoke → Agent | Executes single VM action (`start`, `stop`, `reboot`, `snapshot`, `backup`) via agent. |
| `PXMX_VM_ACTION_BULK` | Hub → Spoke → Agents | Groups and executes lifecycle actions across multiple VMs in parallel per agent. |
| `PXMX_CLONE_VM` | Hub → Spoke → Agent | Clones a template VM to a new VMID with name, resource pool, and tenant tags. |
| `PXMX_LIST_POOLS` | Hub → Spoke → Agents | Aggregates Proxmox resource pools across all connected agents. |
| `PXMX_LIST_ISOS` | Hub → Spoke → Agent | Lists ISO images present across storage volumes on a given node. |
| `PXMX_LIST_STORAGES` | Hub → Spoke → Agent | Queries storage volumes on a target node accepting specified content types. |
| `PXMX_DRIVE_HEALTH` | Hub → Spoke → Agent | Queries physical drive telemetry, wear-leveling, and SMART health for a node (routed to the agent on that host), or for every server when no node is given (fans out to all agents). |
| `PXMX_INSTALL_SSACLI` | Hub → Spoke → Agent | Triggers automated HPE SSACLI package installation on an HPE server node. |
| `PXMX_CREATE_VM` | Hub → Spoke → Agent | Creates and configures a new QEMU virtual machine from an ISO image. |
| `PXMX_NODE_MAINTENANCE` | Hub → Spoke (`SPOKE_RELAY`) → Agent | `{node, enable}`: runs `ha-manager crm-command node-maintenance enable\|disable <node>` (argv, no shell) for a member of the agent's cluster. The node name must match `^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$`. |
| `PXMX_NODE_REBOOT` | Hub → Spoke (`SPOKE_RELAY`) → Agent | `{node}`: reboots a cluster member that is in HA maintenance mode. Re-checks live and refuses unless the HA status shows the node in maintenance and no guest is running on it (it does not drain guests itself). This host reboots via `shutdown -r +1`; another node via `pvesh create /nodes/<node>/status --command reboot` (argv, no shell). Same node-name rule. |
| `PXMX_SAFETY_EVIDENCE` | Hub → Spoke (`SPOKE_RELAY`) → owning Agent | Read-only local safety evidence; see the contract below. |
| `PXMX_DRAIN_RECHECK` | Hub → Spoke (`SPOKE_RELAY`) → owning Agent | Read-only, advisory recheck of a typed inventory-read drain failure; it never clears the failure or authorizes reboot. |
| `PXMX_EVAC_OBSERVATION` | Hub → Spoke (`SPOKE_RELAY`) → owning Agent | Read-only local guest and unbound migration-task counts; it does not establish progress or completion. |
| `OS_UPDATE_CHECK` | Hub → Spoke → Agent | Clustered hosts advertise `maintenance-safety-v2` and report fresh `maintenance_status`, including `maintenance_safety_v2` and `maintenance_intent_pending`. Clearance requires success and exact false maintenance, draining, busy and pending intent; unknown state is not clearance. |
| `OS_MAINTENANCE` | Hub → Spoke → Agent | Generic `AGENT_OS_MAINTENANCE` and manual enables share the owning Proxmox spoke's mutex and fresh all-peer checks. CRM, every LRM and the nondestructive native `ha/crm_commands` queue must agree; an own-node intent is saved before enable and retained until verified disable and guest restoration. An idle active own manual target may repeat only with pending ownership strictly true; untracked maintenance requires verified disable first. Startup proof runs in the background and fails closed while unverified. |
| Maintenance recovery | Agent → Hub | Disable requires a newer healthy local LRM publication, CRM online and no native requests before restoring guests. HA shutdown records remain until live HA verifies `started`; no manual HA guest starts. Completed patch, maintenance and reboot replies wake telemetry immediately. Older unguarded clustered enables refuse; standalone compatibility remains. See canonical `lm/docs/pxmx.md`. |
| `INSTALL_CERT` | Hub → Spoke → Agent | Relays TLS certificate and private key to agent for local `pveproxy` installation. |

On startup the host agent refreshes package lists and scans for updates in the background without installing or rebooting. `AGENT_HEARTBEAT.data.os_update_scan` and `OS_UPDATE_CHECK.os_update_scan` carry `schema: "pxmx-os-update-scan-v1"`, `scan_id`, `state` (`scanning`, `completed`, or `error`), `boot_id`, Unix `started_at` and nullable `finished_at`, `refresh`, and monotonic inventory `age_seconds` (null unless completed); errors also carry `error`. `refresh_state` is `succeeded`, `failed`, or `unknown`, and `refresh_age_seconds` is the monotonic age of the last successful full refresh for this boot only when that state is `succeeded`. An incomplete refresh retains legacy inventory and diagnostics but reports failed refresh provenance; later non-refresh checks do not clear that failure. Package apply invalidates the provenance. Concurrent checks share the active scan and wait up to 210 seconds for it without cancelling it; heartbeats remain independent. A completed `refresh:false` check reuses the same-boot sample for up to five minutes, with `scan_checked_at` equal to `finished_at`; `refresh:true` starts a new refresh when no scan is running. Reboot-required, maintenance status and boot identity are read live in each completed check. The heartbeat repeats the latest state on reconnect; this package sample is not proof of reboot recovery.

An `OS_UPDATE_CHECK` reply also carries `live_status` (`schema: "pxmx-os-live-status-v1"`) with the matching `scan_id` and independently sampled `boot_id`, `reboot_required`, and `maintenance` components. Each has a `state` and `value`; unknown components have a null value and an error code. Reboot markers that cannot be read are unknown, not absent. Cluster maintenance is verified only for a valid current status; a single-node, no-cluster response leaves maintenance unknown because it does not prove standalone topology. The boot ID is checked before and after the probes against the inventory boot. Eligibility and features remain inventory-derived, not live status. Neither the inventory nor `live_status` proves HA recovery.
| `VNC_START` | Hub → Spoke → Agent | Establishes authenticated noVNC console session, returning VNC ticket. |
| `VNC_FRAME_DOWN` | Hub → Spoke → Agent | Relays browser input frames to node VNC session. |
| `VNC_DISCONNECT` | Hub → Spoke → Agent | Tears down active VNC console session. |
| `SHELL_START` | Hub → Spoke → Agent | Spawns interactive administrative PTY shell session on target node. |
| `SHELL_IN` / `SHELL_RESIZE` | Hub → Spoke → Agent | Streams terminal input and window resize events to the active PTY shell. |
| `SHELL_DISCONNECT` | Hub → Spoke → Agent | Closes active host shell session. |

`PXMX_SAFETY_EVIDENCE` takes `{}` and is sent via `SPOKE_RELAY` with `target_agent_id` set to the owning agent. A successful response has `schema: "pxmx-safety-evidence-v1"`, `node`, `clustered`, `cluster_members`, `ha_states`, `maintenance_intent_pending`, `startup_recovery_verified`, `maintenance_busy`, `draining`, `drain_failed`, `drain_failure_detail`, `shutdown_pending`, `shutdown_unresolved`, `preflight_active`, `running_guests`, `blockers`, `sampled_at` (Unix seconds at sampling start), and `elapsed_seconds`. `shutdown_unresolved` is true if a record lacks a verified HA `stopped` phase, including legacy non-HA records; neither flag proves current-run ownership. Standalone-looking topology returns an error because missing cluster metadata can also result from an unavailable cluster filesystem; it is not proof of standalone operation. Blockers use the existing preflight's lock/task format, restricted to this node; aggregate evidence from every unique cluster member. The agent requests cancellation after 10 seconds; the relay timeout is 15 seconds, and subprocess cleanup may take longer.

This is an advisory, non-atomic sample, not permission to reboot. A recorded HA `stopped` phase is historical, not proof of the guest's current state. Reject stale, missing, malformed, timed-out, unsupported, or inconsistent samples, and age them from the hub's request start rather than trusting the agent clock. It does not detect external patching or pending reboot, nor independently verify recovery following reboot. Hypervisors immediate reboot and OS Updates maintenance initiation have different guards; actual operations must still perform their live checks.

`PXMX_DRAIN_RECHECK` takes `{}` and returns `pxmx-drain-recheck-v1` with `node`, `cluster_members`, `ha_states`, `maintenance_intent_pending`, `sampled_at`, `elapsed_seconds`, and `reboot_authorized: false`, or an error. It checks a typed inventory-read failure, fresh inventory, all active cluster tasks, HA state, local guest and recovery state; existing or unresolved shutdown records, legacy failure types and unknown data refuse. It is advisory and does not change the existing reboot guard. An old agent returns an unknown-command error.

`PXMX_EVAC_OBSERVATION` takes `{}` and returns `pxmx-evac-observation-v1`: `node`, `sampled_at`, `elapsed_seconds`, `running_guest_count`, `observed_migration_count`, `task_binding: "unbound"`, `progress: "unknown"`, `terminal: "unknown"`, `drain_failure_detail`, and `reboot_authorized: false`. Counts are non-atomic local observations, not drain ownership, progress, completion or reboot permission; failed, unsupported, malformed, truncated or stale observations remain unknown. The agent requests cancellation after 15 seconds; subprocess cleanup may take longer. Historical config-read failures are sanitized to guest kind and local/remote owner scope; they do not prove the current config state. Missing details or state after an agent restart are unknown. The evidence includes host-wide counts and may include guest IDs; the hub must authorize each guest before displaying its ID or including its activity in tenant-visible counts. The aggregate counts themselves contain no guest identities to authorize or filter; cluster or spoke ownership alone is insufficient. Diagnostic errors return generic messages without raw exception text.

---

## Agent Commands Reference Table

Commands handled by `agent/src/agent.py` on the Proxmox host:

Fresh running-inventory verification covers the changed missing-configuration and changed-HA-owner drain error paths, not every pre-existing drain race. The unchanged readable-configuration external-stop race is tracked separately in [#292](https://github.com/lbockenstedt/pxmx/issues/292); aggregate disable deadlines are tracked in [#291](https://github.com/lbockenstedt/pxmx/issues/291).

| Command | Handler / Subsystem | Description |
| :--- | :--- | :--- |
| `UPDATE_CONFIG` | `agent.py` / `managed_crontab` | Updates agent runtime settings, reconciles crontabs, and toggles CS loops. |
| `GET_VM_LIST` | `agent.py:get_vm_list` | Queries local `qm` and `pct` for all configured guest domains and containers. |
| `GET_NODE_STATS` | `agent.py:get_node_stats` | Queries local PVE node stats (CPU, RAM, swap, storage). |
| `GET_SYSTEM_STATS` | `agent.py:collect_metrics` | Collects system hardware and performance telemetry. |
| `SET_LOG_LEVEL` | `agent.py:set_log_level` | Adjusts runtime logging verbosity dynamically. |
| `RUN_COMMAND` | `command_runner.py` | Runs signed local system commands with timeouts and buffer truncation limits. |
| `CS_COMMAND` | `cs_commands.py` / `cs_sim.py` | Dispatches Client-Sim commands (fast sync actions or async background jobs). |
| `CS_CREATE_PROXMOX_TOKEN` | `agent.py:_provision_proxmox_token` | Provisions an administrative API token via local `pvesh` for hub integration. |
| `PXMX_VM_ACTION` | `pve_cmds.py:vm_action_any` | Executes start, stop, reboot, snapshot, or vzdump backup on a guest. |
| `PXMX_VM_ACTION_BULK` | `pve_cmds.py` (concurrency sem) | Executes lifecycle actions across a batch of VMs on this host. |
| `PXMX_LIST_STORAGE` | `pve_cmds.py:list_backup_storages` | Identifies storage destinations supporting backup archives. |
| `PXMX_RETAG_TENANT` | `pve_cmds.py:retag_tenant` | Replaces tenant tags on all local guest configs matching the target tag. |
| `OS_UPDATE_CHECK` | `os_update.py:check_updates` | Checks for pending Debian/PVE package updates via apt. |
| `OS_UPDATE_APPLY` | `os_update.py:apply_updates` | Performs unattended dist-upgrade (guarded against active provisioning). |
| `PXMX_GET_IDENTITY` | `agent.py` | Reports agent ID, hostname, and active spoke connection coordinates. |
| `PXMX_POOL_ADD_VMS` | `pve_cmds.py:pool_add_vms` | Adds designated simulation VMs into a Proxmox resource pool. |
| `PXMX_APPLY_SIM_TAGS` | `pve_cmds.py:apply_sim_tags` | Asynchronously writes client-simulation metadata tags to local guests. |
| `PXMX_CLONE_VM` | `pve_cmds.py:clone_vm_any` | Clones template guest, sets network and tenant labels, assigns resource pool. |
| `PXMX_LIST_POOLS` | `agent.py:list_pools` | Queries cluster resource pools configured on this host. |
| `PXMX_LIST_ISOS` | `agent.py:list_node_isos` | Inspects node storages for ISO installation images. |
| `PXMX_LIST_STORAGES` | `agent.py:list_node_storages` | Queries node storage configurations for image/disk allocations. |
| `PXMX_DRIVE_HEALTH` | `drive_health.py` | Executes `smartctl` and `ssacli` drive audits and returns wear/alerting telemetry. |
| `PXMX_INSTALL_SSACLI` | `drive_health.py:install_ssacli_if_needed` | Installs HPE Smart Storage Administrator tools on HPE hardware. |
| `PXMX_NODE_MAINTENANCE` | `pve_cmds.py:set_ha_node_maintenance` | HA maintenance on/off for any node of this cluster (hub Hypervisors → Nodes **Maintenance** button). `GET_NODE_STATS` / telemetry also flag each node `maintenance: true\|false` from `/cluster/ha/status/manager_status`. |
| `PXMX_NODE_REBOOT` | `pve_cmds.py:reboot_ha_node` | Reboot a node already in HA maintenance with no guests running (hub Hypervisors → Nodes **Reboot** button). |
| `PXMX_CREATE_VM` | `agent.py` (`pvesh create`) | Creates a new QEMU VM from ISO with specified disk, memory, CPU, and network. |
| `VNC_START` | `agent.py:_start_vnc_session` | Spawns `vncproxy` via `pvesh`, connects local WebSocket, and returns ticket. |
| `VNC_FRAME_DOWN` | `agent.py` (Queue drain) | Relays incoming RFB frames from browser to the Proxmox VNC socket. |
| `VNC_DISCONNECT` | `agent.py:_vnc_teardown` | Closes VNC socket connection and releases session structures. |
| `SHELL_START` | `agent.py:_start_shell_session` | Forks local PTY with interactive bash shell for web terminal access. |
| `SHELL_IN` | `agent.py:_shell_write` | Forwards user keystrokes into the active PTY master file descriptor. |
| `SHELL_RESIZE` | `agent.py:_shell_resize` | Sets terminal window size via `TIOCSWINSZ` ioctl call. |
| `SHELL_DISCONNECT` | `agent.py:_shell_teardown` | Terminates shell child process and releases master PTY file descriptor. |
| `INSTALL_CERT` | `agent.py:install_cert` | Deploys TLS certificates to `pveproxy` using `pvenode cert set`. |
| `START_BACKUP` | `template_ops.py` | Triggers background vzdump backup and streams archive to repository. |
| `REFRESH_TEMPLATE` | `template_ops.py` | Restores base template from archive after purging sim VMs. |

---

## Installation & Environment Configuration

Installers are idempotent — re-running updates code while preserving configuration and credentials.

### 1. Spoke Coordinator Installation (`install_pxmx.sh`)

Run in the dedicated spoke container or VM:

```bash
curl -sSL https://raw.githubusercontent.com/lbockenstedt/pxmx/main/install_pxmx.sh \
  | sudo bash -s -- --hub wss://lm-hub.example.com:443
```

| Flag | Description |
| :--- | :--- |
| `--hub URL` | LM Hub WebSocket URL (`wss://<host>:443`). Bare host is automatically normalized. |
| `--id`, `--name` | Spoke identifier (defaults to `<hostname>-spoke`). |
| `--secret` | Pre-shared key for authenticating with the hub. |
| `--hub-secret` | Hub PSK for automated auto-approval. |
| `--tls-verify` | Enables strict TLS certificate validation. |
| `--tls-ca-cert PATH` | Path to custom CA certificate for TLS verification. |
| `--loopback` | Enables loopback mode for co-located (all-in-one) hub/spoke installations. |
| `--infra-only` | Installs host-level prerequisites without starting spoke daemon. |

**Spoke Environment Variables (`/opt/lm/pxmx/.env`):**
- `HUB_URL`: Target LM Hub WebSocket endpoint.
- `SPOKE_ID`: Unique identifier for this spoke coordinator.
- `SPOKE_SECRET`: Pre-shared authentication secret.
- `HUB_SECRET`: Hub auto-approval secret.
- `LM_PXMX_AGENT_PORT`: Agent listener port (default `443` standalone, `8443` loopback).
- `LM_TLS_CERT`, `LM_TLS_KEY`: Paths to TLS certificates for the agent listener.
- `LM_HUB_TLS_VERIFY`, `LM_HUB_CA_CERT`: Hub certificate validation settings.

### 2. Host Agent Installation (`agent/install_agent.sh`)

Run directly **on each Proxmox VE host** as root:

```bash
curl -sSL https://raw.githubusercontent.com/lbockenstedt/pxmx/main/agent/install_agent.sh \
  | sudo bash -s -- --spoke-ip <spoke-ip>
```

| Flag | Description |
| :--- | :--- |
| `--spoke-ip IP` | IP address of the pxmx spoke. Automatically negotiates scheme, port, and `/ws/agent` path. |
| `--spoke-url URL` | Explicit full WebSocket URL to the spoke agent listener. |
| `--id` | Unique agent identifier (defaults to host hostname). |
| `--secret` | Agent pre-shared key matching spoke configuration. |
| `--reset-identity` | Do not carry over this host's `AGENT_SECRET` or `INSTALL_UUID`; the agent mints a new install UUID at first start. Use on a cloned or restored host, together with `--id` (or a new hostname): the agent id defaults to the hostname, so a clone that keeps it still collides with the original on the hub. Without the flag a re-install keeps the install UUID, so the hub does not log a `reimaged` event. |

**Agent Environment Variables (`/etc/lm-agent/config.json` or systemd unit):**
- `SPOKE_URL`: Pinned WebSocket endpoint for the parent spoke coordinator.
- `AGENT_ID`: Unique identity for this host agent.
- `AGENT_SECRET`: HMAC authentication secret.
- `LM_HUB_TLS_VERIFY`, `LM_HUB_CA_CERT`: Certificate verification configuration.

---

## Testing & Verification

Execute the test suites from the repository root:

```bash
# Run spoke tests
pytest tests

# Run agent tests
pytest agent/tests
```