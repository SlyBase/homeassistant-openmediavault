"""DataUpdateCoordinator for OpenMediaVault."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_MAX_CONSECUTIVE_FAILURES,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_COMPOSE_PROJECTS,
    CONF_SELECTED_CONTAINERS,
    CONF_SELECTED_CRON_JOBS,
    CONF_SELECTED_DISKS,
    CONF_SELECTED_FILESYSTEMS,
    CONF_SELECTED_K8S_WORKLOADS,
    CONF_SELECTED_NETWORK_INTERFACES,
    CONF_SELECTED_RAIDS,
    CONF_SELECTED_SERVICES,
    CONF_SELECTED_VMS,
    CONF_SELECTED_ZFS_POOLS,
    CONF_SMART_INTERVAL,
    CONF_SMART_POLLING_DISABLED,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .exceptions import (
    OMVApiError,
    OMVAuthError,
    OMVConnectionError,
    OMVTwoFactorRequiredError,
)
from .omv_api import OMVAPI

_LOGGER = logging.getLogger(__name__)
_HWINFO_REFRESH_MULTIPLIER = 1
_COMPOSE_LIST_PARAMS = {"start": 0, "limit": 999}
# zfs.listDatasets/getAllSnapshots index start/limit/sortfield/sortdir
# directly without validation — all four params must always be passed.
_ZFS_TREE_PARAMS = {"start": 0, "limit": -1, "sortfield": None, "sortdir": None}
_COMPOSE_BG_VOLUME_PARAMS = {
    "start": 0,
    "limit": -1,
    "sortdir": "asc",
    "sortfield": "name",
}
_CONTAINER_STATE_TO_PROJECT_STATUS = {
    "created": "DOWN",
    "dead": "DOWN",
    "exited": "STOPPED",
    "paused": "STOPPED",
    "restarting": "UP",
    "running": "UP",
}
_SMART_ATTRIBUTE_NAMES = (
    "Raw_Read_Error_Rate",
    "Spin_Up_Time",
    "Start_Stop_Count",
    "Reallocated_Sector_Ct",
    "Seek_Error_Rate",
    "Load_Cycle_Count",
    "UDMA_CRC_Error_Count",
    "Multi_Zone_Error_Rate",
    "Power_On_Hours",
    "Power_Cycle_Count",
    "Current_Pending_Sector",
    "Offline_Uncorrectable",
    "Reported_Uncorrect",
    "CRC_Error_Count",
    "Unsafe_Shutdown_Count",
    "Host_Writes_32MiB",
    "Host_Reads_32MiB",
    # SATA-SSD wear/endurance attributes (Issue #54)
    "Wear_Leveling_Count",
    "Percent_Lifetime_Remain",
    "SSD_Life_Left",
    "Media_Wearout_Indicator",
    "Total_LBAs_Written",
    "Total_LBAs_Read",
)
# Standardized ATA SMART attribute IDs mapped to the canonical attribute
# name used throughout this integration. Vendors name the same attribute
# differently (Issue #167: SanDisk SSDs report ID 199 as "SATA_CRC_Error"
# instead of "UDMA_CRC_Error_Count"); OMV exposes the numeric ID for every
# attribute record, so the ID is used as a fallback when the name is unknown.
_SMART_ATTRIBUTE_ID_ALIASES = {
    199: "UDMA_CRC_Error_Count",
}
# Attributes whose normalized SMART "value" column is needed in addition to the
# raw value (wear derivation, Issue #54); stored as "<attrname>__value".
_SMART_VALUE_ATTRIBUTE_NAMES = (
    "Wear_Leveling_Count",
    "Percent_Lifetime_Remain",
    "SSD_Life_Left",
    "Media_Wearout_Indicator",
)
# smartctl reports NVMe data units in blocks of 1000 x 512 bytes.
_NVME_DATA_UNIT_BYTES = 512_000
_ATA_LBA_BYTES = 512
_BYTES_PER_TB = 1_000_000_000_000
# Mapping of "SMART/Health Information (NVMe Log 0x02)" labels to record keys.
_NVME_HEALTH_FIELDS = {
    "Available Spare": "available_spare",
    "Available Spare Threshold": "available_spare_threshold",
    "Percentage Used": "percentage_used",
    "Data Units Read": "data_units_read",
    "Data Units Written": "data_units_written",
    "Power On Hours": "power_on_hours",
    "Unsafe Shutdowns": "unsafe_shutdowns",
    "Media and Data Integrity Errors": "media_errors",
}
_GPU_CUR_FREQ_PATH = "/sys/class/drm/card0/gt_cur_freq_mhz"
_GPU_MAX_FREQ_PATH = "/sys/class/drm/card0/gt_max_freq_mhz"
_GPU_CONFIRMATION_CYCLES = 2
# Kubernetes (openmediavault-k8s plugin, Kubectl RPC service). One
# Kubectl.getList call returns all workload controllers plus their pods;
# PodMetrics (metrics-server) is fetched separately so a missing
# metrics-server never takes the workloads down with it.
_K8S_SERVICE_NAME = "k3s"
_K8S_WORKLOAD_LIST_PARAMS = {
    "type": "deployments,statefulsets,daemonsets,pods",
    "start": 0,
    "limit": -1,
}
_K8S_POD_METRICS_LIST_PARAMS = {"type": "pods.metrics.k8s.io", "start": 0, "limit": -1}
_K8S_NODE_LIST_PARAMS = {"type": "nodes", "start": 0, "limit": -1}
# Node allocatable CPU only changes when the node is resized; refresh it about
# once an hour at the default 60 s scan interval instead of on every poll.
_K8S_NODES_REFRESH_MULTIPLIER = 60
_K8S_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
# Options of the k8s_workload_state ENUM sensor, in evaluation order.
K8S_WORKLOAD_STATES: tuple[str, ...] = (
    "scaled_down",
    "unavailable",
    "progressing",
    "degraded",
    "running",
)
# DNS-1123 subdomain: the format Kubernetes enforces for namespace and pod
# names. Validated before a name is passed to Kubectl.delete (defence in
# depth — OMV additionally escapeshellarg()s every argument).
_K8S_NAME_PATTERN = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
_K8S_NAME_MAX_LENGTH = 253
_K8S_DEFAULT_GRACE_PERIOD = 30
# Kubectl.delete blocks until the pod is gone (up to its grace period), so the
# per-call client timeout follows the grace period, bounded below by the
# regular request timeout and above by OMV's own nginx/PHP request limit.
_K8S_DELETE_TIMEOUT_MARGIN = 15
_K8S_DELETE_TIMEOUT_MIN = 30
_K8S_DELETE_TIMEOUT_MAX = 85
# Binary (Ki, Mi, ...) and decimal (n, u, m, k, M, ...) Kubernetes quantity
# suffixes as multipliers of the base unit (cores for CPU, bytes for memory).
_K8S_QUANTITY_SUFFIXES: dict[str, float] = {
    "Ki": 1024.0,
    "Mi": 1024.0**2,
    "Gi": 1024.0**3,
    "Ti": 1024.0**4,
    "Pi": 1024.0**5,
    "Ei": 1024.0**6,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "P": 1e15,
    "E": 1e18,
}
_K8S_QUANTITY_PATTERN = re.compile(
    r"^(?P<number>[+-]?(?:\d+\.?\d*|\.\d+))"
    r"(?:(?P<exponent>[eE][+-]?\d+)|(?P<suffix>Ki|Mi|Gi|Ti|Pi|Ei|[numkMGTPE]))?$"
)
_BYTES_PER_MIB = 1024 * 1024


class OMVDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch and normalize data from OpenMediaVault."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: OMVAPI,
        *,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.config_entry = config_entry
        self.api = api
        self.omv_version = 0
        self._hwinfo: dict[str, Any] = {}
        self._hwinfo_counter = 0
        self._network_counters: dict[str, dict[str, float]] = {}
        self._inventory_source: dict[str, Any] = {}
        self._last_stable_gpu: dict[str, Any] = {}
        self._gpu_load_counter: int = 0
        self._last_valid_data: dict[str, Any] = {}
        # Issue #82: bound the cached-data fallback below to
        # CONF_MAX_CONSECUTIVE_FAILURES consecutive failures, and expose live
        # per-poll reachability independent of the bounded fallback so it can
        # be surfaced even while other entities are still frozen on cache.
        self._consecutive_failures: int = 0
        self.reachable: bool = True
        # Canonical device paths for which getAttributes permanently fails
        # (e.g. NVMe or other non-ATA disks that return HTTP 500). Populated on
        # first failure; skipped on all subsequent polls to avoid log spam.
        self._smart_no_attributes: set[str] = set()
        # Canonical device paths for which getExtendedInformation permanently
        # fails (Issue #54) — same pattern as _smart_no_attributes.
        self._smart_no_extended: set[str] = set()
        # SMART cache (Issue #41): SMART RPCs wake disks from standby, so they
        # run only every CONF_SMART_INTERVAL seconds. The cached records and
        # per-canonical attributes are re-applied to freshly enumerated disks on
        # every cycle so SMART/temperature entities stay populated in between.
        self._smart_records_cache: list[dict[str, Any]] = []
        self._smart_attributes_cache: dict[str, dict[str, Any]] = {}
        self._smart_nvme_cache: dict[str, dict[str, Any]] = {}
        self._smart_last_poll: float | None = None
        # Disk inventory cache (Issue #115): DiskMgmt.enumerateDevices
        # triggers smartctl via omv-engined on OMV, which keeps disks
        # active and prevents spindown. The raw disk records are
        # fetched at most once per CONF_SMART_INTERVAL seconds and
        # cached; normalisation runs on every cycle from the cached
        # data so disk entities stay populated in between.
        self._disk_inventory_cache: list[dict[str, Any]] = []
        self._disk_inventory_last_poll: float | None = None
        # Filesystem cache (Issue #134): FileSystemMgmt.enumerateFilesystems
        # runs `blkid` on the OMV side, which probes every block device
        # and prevents spindown. The raw records are fetched at most once
        # per CONF_SMART_INTERVAL seconds and cached; normalisation runs on
        # every cycle from the cached data so fs entities stay populated.
        self._filesystem_cache: list[dict[str, Any]] = []
        self._filesystem_last_poll: float | None = None
        # Device-registry bookkeeping (Issue #83): the HA device id (not the
        # OMV identifier tuple) of the pre-registered hub device and each
        # compose-project device, used as `via_device_id` by entity.py.
        # Populated by __init__.py's _async_register_hierarchy_devices()
        # after the first refresh, before entity setup — not OMV data, so it
        # is intentionally outside _async_update_data/filter_data_by_selection.
        self.hub_device_id: str | None = None
        self.project_device_ids: dict[str, str] = {}
        self.zfs_pool_device_ids: dict[str, str] = {}
        # Issue #118: core inventories fetched through _fetch_or_empty whose
        # RPC failed on the current refresh. A swallowed error collapses such a
        # collection to [], which looks identical to a genuinely empty
        # inventory — the registry cleanup must therefore not prune entries
        # while this is non-empty.
        self._degraded_collections: set[str] = set()
        # Kubernetes node cache: allocatable CPU is only needed to turn
        # workload millicores into a percentage and rarely changes, so
        # Kubectl.getList {"type": "nodes"} runs on its own slow cadence.
        self._k8s_nodes_cache: list[dict[str, Any]] = []
        self._k8s_nodes_counter: int = 0

    @property
    def degraded_collections(self) -> frozenset[str]:
        """Return the core collections that failed to fetch on the last refresh.

        A non-empty result means the current ``data`` is not a verified
        complete inventory (Issue #118), so stale-registry pruning must be
        skipped for this refresh: entities stay registered and report
        unavailable instead of being deleted.
        """
        return frozenset(self._degraded_collections)

    async def async_init(self, system_info: dict[str, Any]) -> None:
        """Initialize version metadata from the initial connect response."""
        self._hwinfo = self._normalize_hwinfo(system_info)
        self._hwinfo_counter = _HWINFO_REFRESH_MULTIPLIER
        version_str = str(self._hwinfo.get("version", "0"))
        match = re.match(r"(\d+)", version_str)
        self.omv_version = int(match.group(1)) if match else 0
        _LOGGER.info(
            "OMV %s detected (major: %d) at %s",
            version_str,
            self.omv_version,
            self.api.base_url,
        )

    async def _async_call_compose_service(self, method: str, params: dict[str, Any]) -> Any:
        """Call a Compose RPC method, falling back between the 'Compose' and 'compose' service names.

        Args:
            method: The Compose RPC method to call (e.g. "doCommand", "doContainerCommand").
            params: The parameters to pass to the RPC call.

        Returns:
            The raw RPC response, with background-task output resolved for logging.

        Raises:
            OMVApiError: When neither the 'Compose' nor 'compose' service accepts the call.
            OMVConnectionError: When the OMV host is unreachable.
        """
        response: Any = None
        last_error: OMVApiError | OMVConnectionError | None = None
        for service in ("Compose", "compose"):
            try:
                response = await self.api.async_call(service, method, params)
                _LOGGER.debug(
                    "Compose command %s.%s params=%s response=%s",
                    service,
                    method,
                    params,
                    response,
                )
                break
            except (OMVApiError, OMVConnectionError) as err:
                last_error = err
                _LOGGER.debug(
                    "Compose command %s.%s failed params=%s error=%s",
                    service,
                    method,
                    params,
                    err,
                )
        else:
            if last_error is None:
                raise OMVApiError("No Compose service available")
            raise last_error

        filename = self._extract_background_filename(response)
        if filename:
            output = await self._async_read_exec_output(filename)
            if output:
                _LOGGER.debug(
                    "Compose command background output filename=%s output=%s",
                    filename,
                    output,
                )

        return response

    async def async_execute_compose_command(self, params: dict[str, Any]) -> Any:
        """Execute a compose project command and surface background-task output in logs.

        Args:
            params: The parameters for the Compose 'doCommand' RPC (e.g. project uuid/command).

        Returns:
            The raw RPC response.

        Raises:
            OMVApiError: When neither the 'Compose' nor 'compose' service accepts the call.
            OMVConnectionError: When the OMV host is unreachable.
        """
        return await self._async_call_compose_service("doCommand", params)

    async def async_execute_container_command(self, container_id: str, command: str) -> Any:
        """Execute a per-container compose command and surface background-task output in logs.

        Args:
            container_id: The Docker container id or name to target.
            command: The container command to run (e.g. "start", "stop", "restart").

        Returns:
            The raw RPC response.

        Raises:
            OMVApiError: When neither the 'Compose' nor 'compose' service accepts the call.
            OMVConnectionError: When the OMV host is unreachable.
        """
        return await self._async_call_compose_service(
            "doContainerCommand",
            {"id": container_id, "command": command, "command2": ""},
        )

    async def async_execute_vm_command(self, vm: dict[str, Any], command: str) -> Any:
        """Execute a KVM/LXC guest command via the openmediavault-kvm plugin.

        ``Kvm.doCommand`` requires the VM name plus ``virttype`` and the
        port fields from the normalized VM record; ``"n/a"`` is what the
        plugin itself reports when no port is assigned and is safe to pass
        back.

        Args:
            vm: A normalized VM record from ``coordinator.data["kvm"]``
                (needs ``name``/``vm_key``, ``virttype``, ``vncport``,
                ``spiceport``).
            command: The guest command (e.g. "poweron", "poweroff",
                "reboot").

        Returns:
            The raw RPC response.

        Raises:
            OMVApiError: When the Kvm RPC rejects the call or is absent.
            OMVConnectionError: When the OMV host is unreachable.
        """
        params = {
            "command": command,
            "name": str(vm.get("name") or vm.get("vm_key") or ""),
            "virttype": str(vm.get("virttype") or "vm"),
            "vncport": str(vm.get("vncport") or "n/a"),
            "spiceport": str(vm.get("spiceport") or "n/a"),
            "hostport": "n/a",
            "hostport2": "n/a",
        }
        response = await self.api.async_call("Kvm", "doCommand", params)
        _LOGGER.debug("Kvm.doCommand command=%s name=%s", params["command"], params["name"])
        return response

    async def async_execute_rsync_job(self, uuid: str) -> Any:
        """Start one rsync job via Rsync.execute (fire-and-forget).

        ``Rsync.execute`` returns an execBgProc background filename. Jobs can
        run for hours, so the background output is intentionally never
        polled.

        Args:
            uuid: The rsync job uuid from ``coordinator.data["rsync"]``.

        Returns:
            The raw RPC response (the background output filename).

        Raises:
            OMVApiError: When the Rsync RPC rejects the call or is absent.
            OMVConnectionError: When the OMV host is unreachable.
        """
        response = await self.api.async_call("Rsync", "execute", {"uuid": uuid})
        _LOGGER.debug("Rsync.execute uuid=%s background file=%s", uuid, response)
        return response

    async def async_execute_cron_job(self, uuid: str) -> Any:
        """Trigger one user-defined cron job via Cron.execute (fire-and-forget).

        ``Cron.execute`` returns an execBgProc background filename. Cron
        commands are arbitrary shell commands that may run for a long time,
        so the background output is intentionally never polled.

        Args:
            uuid: The cron job uuid from ``coordinator.data["cron"]``.

        Returns:
            The raw RPC response (the background output filename).

        Raises:
            OMVApiError: When the Cron RPC rejects the call.
            OMVConnectionError: When the OMV host is unreachable.
        """
        response = await self.api.async_call("Cron", "execute", {"uuid": uuid})
        _LOGGER.debug("Cron.execute uuid=%s background file=%s", uuid, response)
        return response

    async def async_scrub_zfs_pool(self, name: str) -> Any:
        """Start a scrub on one ZFS pool via zfs.scrubPool.

        ``zfs.scrubPool`` expects the plain pool name (e.g. ``"tank"``),
        NOT the OMV8 tree id ``root/pool-<Name>``.

        Args:
            name: The plain pool name from ``coordinator.data["zfs"]``.

        Returns:
            The raw RPC response.

        Raises:
            OMVApiError: When the zfs RPC rejects the call or is absent.
            OMVConnectionError: When the OMV host is unreachable.
        """
        response = await self.api.async_call("zfs", "scrubPool", {"name": name})
        _LOGGER.debug("zfs.scrubPool name=%s response=%s", name, response)
        return response

    async def async_k8s_recreate_pods(self, workload: dict[str, Any]) -> int:
        """Delete every live pod of one Kubernetes workload so its controller recreates them.

        Each non-terminating pod is deleted sequentially via
        ``Kubectl.delete {"type": "pod", "name", "namespace"}``. That RPC runs
        ``kubectl delete`` and blocks until the pod is gone, i.e. up to its
        ``terminationGracePeriodSeconds``; the per-call client timeout is
        therefore ``grace_period + 15`` seconds, clamped to 30-85 s. kubectl
        issues the Kubernetes DELETE immediately and only *waits* for the
        termination afterwards, so a client-side timeout is logged as "delete
        requested, termination still in progress" and the next pod is
        processed instead of failing the whole command. All names are
        validated as DNS-1123 before the first RPC, so an invalid name never
        leaves a half-processed workload behind.

        Args:
            workload: A normalized workload record from
                ``coordinator.data["k8s_workloads"]`` (needs ``namespace`` and
                ``pods``).

        Returns:
            The number of delete requests issued (including timed-out ones).

        Raises:
            ValueError: When the namespace or a pod name is not a valid
                Kubernetes (DNS-1123) name.
            OMVApiError: When OMV rejects a delete (e.g. kubectl failed).
            OMVConnectionError: When the OMV host is unreachable for reasons
                other than the client-side timeout described above.
        """
        namespace = str(workload.get("namespace") or "")
        if not self._is_valid_k8s_name(namespace):
            raise ValueError(f"Invalid Kubernetes namespace: {namespace!r}")
        targets = [pod for pod in workload.get("pods") or [] if isinstance(pod, dict) and not pod.get("terminating")]
        for pod in targets:
            if not self._is_valid_k8s_name(pod.get("name")):
                raise ValueError(f"Invalid Kubernetes pod name: {pod.get('name')!r}")

        issued = 0
        for pod in targets:
            pod_name = str(pod["name"])
            grace_period = self._k8s_count(pod.get("grace_period"), _K8S_DEFAULT_GRACE_PERIOD)
            timeout = float(
                min(
                    _K8S_DELETE_TIMEOUT_MAX,
                    max(_K8S_DELETE_TIMEOUT_MIN, grace_period + _K8S_DELETE_TIMEOUT_MARGIN),
                )
            )
            try:
                await self.api.async_call(
                    "Kubectl",
                    "delete",
                    {"type": "pod", "name": pod_name, "namespace": namespace},
                    max_retries=0,
                    timeout=timeout,
                )
            except OMVConnectionError as err:
                if not self._is_timeout_error(err):
                    raise
                _LOGGER.warning(
                    "Kubectl.delete of pod %s/%s did not finish within %.0fs; the delete was "
                    "requested and the pod is still terminating (grace period %ss)",
                    namespace,
                    pod_name,
                    timeout,
                    grace_period,
                )
            else:
                _LOGGER.debug("Kubectl.delete pod %s/%s completed", namespace, pod_name)
            issued += 1
        return issued

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch all coordinator data from OMV, bridging brief recoverable errors with cached data.

        See _handle_update_failure for the bounded cached-data fallback policy.
        """
        try:
            self._degraded_collections = set()
            self._hwinfo_counter += 1
            if self._hwinfo_counter >= _HWINFO_REFRESH_MULTIPLIER or not self._hwinfo:
                self._hwinfo = await self._async_get_hwinfo()
                self._hwinfo_counter = 0

            raw_filesystems = await self._async_fetch_filesystems()
            raw_services = await self._fetch_or_empty("Services", "getStatus", collection="service")
            raw_network = await self._fetch_or_empty("Network", "enumerateDevices", collection="network")
            raw_disks = await self._async_fetch_disk_inventory()
            raw_md_raids: Any = []
            if self.omv_version >= 7:
                # Fetch MdMgmt for OMV 7 *and* OMV 8. OMV 8's DiskMgmt
                # enumerateDevices only returns physical disks (no md state
                # field), so without MdMgmt a degraded array reports "clean"
                # (Issue #93). MdMgmt.enumerateDevices is safe on hosts
                # without the md plugin: _fetch_optional returns [] on failure.
                _LOGGER.debug(
                    "OMV %d: supplementing disk inventory via MdMgmt.enumerateDevices",
                    self.omv_version,
                )
                raw_md_raids = await self._fetch_optional("MdMgmt", "enumerateDevices")

            disks = self._normalize_disks(raw_disks)
            disks = self._augment_disks_with_md_devices(disks, raw_md_raids)
            disks = self._augment_disks_with_logical_storage(disks, raw_filesystems)
            filesystems = self._normalize_filesystems(raw_filesystems, disks)
            services = self._normalize_services(raw_services)
            raids = self._normalize_raids(disks)
            compose = self._normalize_compose(
                await self._fetch_optional(
                    "compose",
                    "getContainerList",
                    _COMPOSE_LIST_PARAMS,
                )
            )
            compose = self._merge_compose_inspect(
                compose,
                await self._fetch_compose_inspect(
                    self._compose_inspect_targets(compose),
                ),
            )
            compose_projects = self._normalize_compose_projects(
                await self._fetch_optional(
                    "compose",
                    "getFileList",
                    _COMPOSE_LIST_PARAMS,
                ),
                compose,
            )
            compose = self._link_compose_projects(compose, compose_projects)
            compose_volumes = self._normalize_compose_volumes(
                await self._fetch_optional_background_json(
                    "Compose",
                    "getVolumesBg",
                    _COMPOSE_BG_VOLUME_PARAMS,
                ),
                compose,
            )
            zfs_pools = self._normalize_zfs_pools(
                await self._fetch_optional("zfs", "listPools"),
                filesystems,
                disks,
            )
            self._apply_storage_metrics(disks, filesystems)

            # Dataset/snapshot RPCs only exist with the zfs plugin — gate on
            # pools so installations without ZFS pay no extra RPC round-trips.
            zfs_datasets: list[dict[str, Any]] = []
            if zfs_pools:
                zfs_datasets = self._normalize_zfs_datasets(
                    await self._fetch_optional("zfs", "listDatasets", _ZFS_TREE_PARAMS)
                )
                snapshot_counts = self._normalize_zfs_snapshots(
                    await self._fetch_optional("zfs", "getAllSnapshots", _ZFS_TREE_PARAMS)
                )
                dataset_counts: dict[str, int] = {}
                for dataset in zfs_datasets:
                    pool_name = str(dataset.get("pool") or "")
                    dataset_counts[pool_name] = dataset_counts.get(pool_name, 0) + 1
                for pool in zfs_pools:
                    pool_name = str(pool.get("name") or "")
                    pool["dataset_count"] = dataset_counts.get(pool_name, 0)
                    pool["snapshot_count"] = snapshot_counts.get(pool_name, 0)

            smart_records = await self._async_collect_smart(disks)

            gpu = await self._async_get_gpu_info()

            # Fetch per-package upgrade details when updates are available.
            # Apt.getUpgradedList reads from the local apt cache (fast, no network).
            upgraded_pkgs: list[dict[str, Any]] = []
            if int(self._hwinfo.get("availablePkgUpdates", 0)) > 0:
                raw_upgraded = await self._fetch_optional("Apt", "getUpgradedList", {"start": 0, "limit": 100})
                upgraded_pkgs = self._records_from_response(raw_upgraded)

            k8s_workloads = await self._async_collect_k8s_workloads(services)

            unfiltered_data: dict[str, Any] = {
                "hwinfo": self._hwinfo,
                "disk": disks,
                "fs": filesystems,
                "service": services,
                "network": self._normalize_network(raw_network),
                "smart": smart_records,
                "compose": compose,
                "compose_projects": compose_projects,
                "compose_summary": self._summarize_compose(compose, services),
                "compose_volumes": compose_volumes,
                "kvm": self._normalize_kvm(await self._fetch_optional("Kvm", "getVmList", {"start": 0, "limit": 999})),
                "tempmon": self._normalize_tempmon(
                    await self._fetch_optional("TempMon", "getSensorsList", {"start": 0, "limit": 100})
                ),
                "zfs": zfs_pools,
                "zfs_datasets": zfs_datasets,
                "raid": raids,
                "gpu": gpu,
                "nut": self._normalize_nut(await self._fetch_optional("Nut", "getStats")),
                "rsync": self._normalize_rsync(
                    await self._fetch_optional("Rsync", "getList", {"start": 0, "limit": -1})
                ),
                # Cron.getList requires the 'type' array — omitting it is an RPC error.
                "cron": self._normalize_cron(
                    await self._fetch_optional(
                        "Cron",
                        "getList",
                        {"start": 0, "limit": -1, "type": ["userdefined"]},
                    )
                ),
                "upgradedList": upgraded_pkgs,
                "k8s_workloads": k8s_workloads,
                "k8s_summary": self._summarize_k8s(k8s_workloads, services),
            }

            self._inventory_source = unfiltered_data
            # Cache valid data for fallback on next failure (Issue #26)
            self._last_valid_data = unfiltered_data
            self._consecutive_failures = 0
            self.reachable = True
            return self.filter_data_by_selection(
                unfiltered_data,
                dict(self.config_entry.options),
            )
        except OMVTwoFactorRequiredError as err:
            # OMV challenged a fresh re-login and no TOTP secret is stored, so
            # nobody can answer it — reauthenticating (and storing the TOTP
            # secret there) enables automatic re-logins instead (Issue #55).
            raise ConfigEntryAuthFailed(
                "OMV re-login requires a two-factor code and no TOTP secret is "
                "stored; reauthenticate and provide the TOTP secret to enable "
                f"automatic re-logins: {err}"
            ) from err
        except OMVAuthError as err:
            # An auth failure surviving the API client's own automatic
            # reconnect — falling back to cached data here would leave
            # entities silently frozen on stale values forever instead of
            # prompting the user to reauthenticate.
            raise ConfigEntryAuthFailed(f"OMV authentication failed: {err}") from err
        except (OMVConnectionError, OMVApiError) as err:
            # Issue #26 / #82: bounded cached-data fallback — see
            # _handle_update_failure. On first refresh there is no cache yet,
            # so the error is propagated to let HA show a proper setup
            # failure instead of hanging.
            if isinstance(err, OMVConnectionError):
                message = f"Cannot connect to OMV: {err}"
            else:
                message = f"OMV API error: {err}"
            return self._handle_update_failure(err, message)
        except Exception as err:
            # Catch-all for unexpected errors (e.g. asyncio.CancelledError from lock contention)
            _LOGGER.error("Unexpected error during OMV data update: %s", err, exc_info=True)
            return self._handle_update_failure(err, f"Unexpected error: {err}")

    def _handle_update_failure(self, err: Exception, message: str) -> dict[str, Any]:
        """Serve cached data within the configured grace window, else raise.

        Args:
            err: The exception that caused this update to fail.
            message: Human-readable message to raise via UpdateFailed if the
                grace window (CONF_MAX_CONSECUTIVE_FAILURES) is exceeded or no
                cached data exists yet.

        Returns:
            The last known good data, filtered by the current resource
            selection, when still within the grace window.

        Raises:
            UpdateFailed: When there is no cached data yet, or the number of
                consecutive failures exceeds CONF_MAX_CONSECUTIVE_FAILURES —
                lets HA mark entities unavailable instead of freezing them on
                stale data indefinitely (Issue #82).
        """
        self.reachable = False
        self._consecutive_failures += 1
        max_failures = self.config_entry.options.get(CONF_MAX_CONSECUTIVE_FAILURES, DEFAULT_MAX_CONSECUTIVE_FAILURES)
        if self._last_valid_data and self._consecutive_failures <= max_failures:
            _LOGGER.warning(
                "API error occurred (%d/%d consecutive failures), using cached data as fallback: %s",
                self._consecutive_failures,
                max_failures,
                err,
            )
            return self.filter_data_by_selection(
                self._last_valid_data,
                dict(self.config_entry.options),
            )
        raise UpdateFailed(message) from err

    def get_live_inventory(self, data: dict[str, Any] | None = None) -> dict[str, list[dict[str, str]]]:
        """Return the current unfiltered resources for the options flow."""
        source = data or self._inventory_source or self.data
        return self.build_inventory(source)

    @staticmethod
    def build_inventory(data: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
        """Build option lists from normalized coordinator data."""
        inventory: dict[str, list[dict[str, str]]] = {
            CONF_SELECTED_DISKS: [],
            CONF_SELECTED_FILESYSTEMS: [],
            CONF_SELECTED_SERVICES: [],
            CONF_SELECTED_NETWORK_INTERFACES: [],
            CONF_SELECTED_RAIDS: [],
            CONF_SELECTED_ZFS_POOLS: [],
            CONF_SELECTED_COMPOSE_PROJECTS: [],
            CONF_SELECTED_CONTAINERS: [],
            CONF_SELECTED_VMS: [],
            CONF_SELECTED_CRON_JOBS: [],
            CONF_SELECTED_K8S_WORKLOADS: [],
        }

        for disk in data.get("disk", []):
            if not isinstance(disk, dict):
                continue
            value = str(disk.get("disk_key") or disk.get("devicename") or "")
            if not value:
                continue
            model = str(disk.get("model") or "").strip()
            label = value if not model or model == "unknown" else f"{value} ({model})"
            inventory[CONF_SELECTED_DISKS].append({"value": value, "label": label})

        for filesystem in data.get("fs", []):
            if not isinstance(filesystem, dict):
                continue
            # ZFS mounts are represented by pool/dataset entities (Issue #113),
            # not by filesystem sensors — offering them here would let the user
            # select a filesystem that silently produces no entity.
            if filesystem.get("type") == "zfs":
                continue
            value = str(filesystem.get("uuid") or "")
            if not value:
                continue
            label = str(filesystem.get("label") or filesystem.get("mountdir") or filesystem.get("devicefile") or value)
            inventory[CONF_SELECTED_FILESYSTEMS].append({"value": value, "label": label})

        for service in data.get("service", []):
            if not isinstance(service, dict):
                continue
            value = str(service.get("name") or "")
            if not value:
                continue
            label = str(service.get("title") or value)
            inventory[CONF_SELECTED_SERVICES].append({"value": value, "label": label})

        for network in data.get("network", []):
            if not isinstance(network, dict):
                continue
            value = str(network.get("uuid") or network.get("devicename") or "")
            if not value:
                continue
            label = str(network.get("devicename") or value)
            inventory[CONF_SELECTED_NETWORK_INTERFACES].append({"value": value, "label": label})

        for raid in data.get("raid", []):
            if not isinstance(raid, dict):
                continue
            value = str(raid.get("device") or raid.get("name") or raid.get("md") or "")
            if not value:
                continue
            label = str(raid.get("devicefile") or value)
            inventory[CONF_SELECTED_RAIDS].append({"value": value, "label": label})

        for pool in data.get("zfs", []):
            if not isinstance(pool, dict):
                continue
            value = str(pool.get("name") or "")
            if not value:
                continue
            inventory[CONF_SELECTED_ZFS_POOLS].append({"value": value, "label": value})

        for project in data.get("compose_projects", []):
            if not isinstance(project, dict):
                continue
            value = str(project.get("project_key") or project.get("name") or "")
            if not value:
                continue
            try:
                total = int(float(project.get("container_total") or 0))
            # Multi-exception parens are mandatory in Python 3; ruff's formatter
            # would strip them to Python-2 syntax, so opt this line out.
            except (TypeError, ValueError):  # fmt: skip
                total = 0
            label = value if total <= 0 else f"{value} ({total})"
            inventory[CONF_SELECTED_COMPOSE_PROJECTS].append({"value": value, "label": label})

        for container in data.get("compose", []):
            if not isinstance(container, dict):
                continue
            value = str(container.get("container_key") or container.get("name") or "")
            if not value:
                continue
            name = str(container.get("name") or value)
            image = str(container.get("image") or "").strip()
            project = str(container.get("project_name") or "").strip()
            label = name
            if project:
                label = f"{label} [{project}]"
            if image:
                label = f"{label} ({image})"
            inventory[CONF_SELECTED_CONTAINERS].append({"value": value, "label": label})

        for vm in data.get("kvm", []):
            if not isinstance(vm, dict):
                continue
            value = str(vm.get("vm_key") or "")
            if not value:
                continue
            inventory[CONF_SELECTED_VMS].append({"value": value, "label": str(vm.get("name") or value)})

        for job in data.get("cron", []):
            if not isinstance(job, dict):
                continue
            value = str(job.get("cron_key") or "")
            if not value:
                continue
            inventory[CONF_SELECTED_CRON_JOBS].append({"value": value, "label": str(job.get("name") or value)})

        for workload in data.get("k8s_workloads", []):
            if not isinstance(workload, dict):
                continue
            value = str(workload.get("workload_key") or "")
            if not value:
                continue
            namespace = str(workload.get("namespace") or "?")
            name = str(workload.get("name") or value)
            label = f"{namespace} / {name} ({workload.get('kind') or '?'})"
            inventory[CONF_SELECTED_K8S_WORKLOADS].append({"value": value, "label": label})

        for key, options in inventory.items():
            unique: dict[str, str] = {}
            for option in options:
                unique.setdefault(str(option["value"]), str(option["label"]))
            inventory[key] = [{"value": value, "label": unique[value]} for value in sorted(unique, key=str.casefold)]

        return inventory

    def filter_data_by_selection(self, data: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        """Filter runtime collections by the persisted selection options."""
        filtered = dict(data)
        filtered["hwinfo"] = data.get("hwinfo", {})

        selected_disks = self._selected_values(options, CONF_SELECTED_DISKS)
        selected_raids = self._selected_values(options, CONF_SELECTED_RAIDS, empty_means_all=True)
        filtered["disk"] = []
        for disk in data.get("disk", []):
            if not isinstance(disk, dict):
                continue

            disk_key = str(disk.get("disk_key") or disk.get("devicename") or "")
            # Selections saved before 2.10.0 hold the volatile devicename;
            # disk_key is now the stable by-id link (Issue #144). Match both
            # so existing selections keep their disks instead of dropping
            # them into the stale-cleanup pass.
            devicename = str(disk.get("devicename") or "")
            if disk.get("israid") or disk.get("is_logical"):
                if selected_raids is None or disk_key in selected_raids or devicename in selected_raids:
                    filtered["disk"].append(disk)
                continue

            if selected_disks is None or disk_key in selected_disks or devicename in selected_disks:
                filtered["disk"].append(disk)

        selected_filesystems = self._selected_values(options, CONF_SELECTED_FILESYSTEMS)
        filesystems = list(data.get("fs", []))
        if selected_filesystems is not None:
            filesystems = [
                filesystem
                for filesystem in filesystems
                if isinstance(filesystem, dict) and str(filesystem.get("uuid") or "") in selected_filesystems
            ]
        filtered["fs"] = filesystems

        selected_services = self._selected_values(options, CONF_SELECTED_SERVICES)
        filtered["service"] = self._filter_collection(
            data.get("service", []),
            selected_services,
            lambda item: str(item.get("name") or ""),
        )

        selected_network = self._selected_values(options, CONF_SELECTED_NETWORK_INTERFACES)
        filtered["network"] = self._filter_collection(
            data.get("network", []),
            selected_network,
            lambda item: str(item.get("uuid") or item.get("devicename") or ""),
        )

        filtered["raid"] = self._filter_collection(
            data.get("raid", []),
            selected_raids,
            lambda item: str(item.get("device") or item.get("name") or item.get("md") or ""),
        )

        selected_zfs = self._selected_values(options, CONF_SELECTED_ZFS_POOLS)
        filtered["zfs"] = self._filter_collection(
            data.get("zfs", []),
            selected_zfs,
            lambda item: str(item.get("name") or ""),
        )
        # Datasets follow the pool selection: a dataset survives only when
        # its owning pool survives the CONF_SELECTED_ZFS_POOLS filter.
        filtered["zfs_datasets"] = self._filter_collection(
            data.get("zfs_datasets", []),
            selected_zfs,
            lambda item: str(item.get("pool") or ""),
        )

        selected_projects = self._selected_values(options, CONF_SELECTED_COMPOSE_PROJECTS)
        selected_containers = self._selected_values(options, CONF_SELECTED_CONTAINERS)
        compose = self._filter_collection(
            data.get("compose", []),
            selected_containers,
            lambda item: str(item.get("container_key") or item.get("name") or ""),
        )
        if selected_projects is not None:
            compose = [
                container
                for container in compose
                if not str(container.get("project_key") or "")
                or str(container.get("project_key") or "") in selected_projects
            ]
        filtered["compose"] = compose

        compose_projects = self._filter_collection(
            data.get("compose_projects", []),
            selected_projects,
            lambda item: str(item.get("project_key") or item.get("name") or ""),
        )
        compose_project_counts = self._compose_project_counts(compose)
        filtered["compose_projects"] = [
            {
                **project,
                **compose_project_counts.get(
                    str(project.get("project_key") or project.get("name") or ""),
                    {
                        "container_total": 0,
                        "container_running": 0,
                        "container_not_running": 0,
                    },
                ),
            }
            for project in compose_projects
        ]

        filtered_container_keys = {
            str(container.get("container_key") or container.get("name") or "")
            for container in compose
            if isinstance(container, dict)
        }
        filtered_container_keys.discard("")
        filtered["compose_volumes"] = [
            volume
            for volume in data.get("compose_volumes", [])
            if isinstance(volume, dict) and str(volume.get("container_key") or "") in filtered_container_keys
        ]

        filtered["smart"] = list(data.get("smart", []))
        filtered["compose_summary"] = self._summarize_compose(
            compose,
            filtered["service"],
        )
        selected_vms = self._selected_values(options, CONF_SELECTED_VMS)
        filtered["kvm"] = self._filter_collection(
            data.get("kvm", []),
            selected_vms,
            lambda item: str(item.get("vm_key") or ""),
        )
        filtered["tempmon"] = list(data.get("tempmon", []))
        filtered["gpu"] = data.get("gpu", {})
        filtered["nut"] = data.get("nut", {})
        filtered["rsync"] = list(data.get("rsync", []))
        # Cron is intentionally NOT filtered here: the cron selection is an
        # opt-in for button creation (button.py reads entry.options directly),
        # not a data filter — the missing-key→select-all semantics of
        # _selected_values must never apply to it.
        filtered["cron"] = list(data.get("cron", []))
        filtered["upgradedList"] = list(data.get("upgradedList", []))
        selected_k8s_workloads = self._selected_values(options, CONF_SELECTED_K8S_WORKLOADS)
        filtered["k8s_workloads"] = self._filter_collection(
            data.get("k8s_workloads", []),
            selected_k8s_workloads,
            lambda item: str(item.get("workload_key") or ""),
        )
        # Like compose_summary, the k8s summary counts only what survives the
        # selection; the k3s gate reads the unfiltered service list so a
        # service de-selection does not hide the Kubernetes summary.
        filtered["k8s_summary"] = self._summarize_k8s(
            filtered["k8s_workloads"],
            data.get("service", []),
        )
        return filtered

    async def _async_get_hwinfo(self) -> dict[str, Any]:
        """Fetch and normalize OMV hardware information."""
        system_info = await self.api.async_call("System", "getInformation")
        hwinfo = self._normalize_hwinfo(system_info if isinstance(system_info, dict) else {})

        # max_retries=0: cpu-temp fails permanently (exit code 1, no sensors)
        # on virtualized OMV hosts (e.g. Proxmox VMs) — retrying with backoff
        # every poll just delays the update and spams ERROR logs (Issue #67).
        cpu_temp = await self._fetch_optional("CpuTemp", "get", max_retries=0)
        if isinstance(cpu_temp, dict):
            temp = self._coerce_optional_float(cpu_temp.get("cputemp"))
            if temp:
                hwinfo["cputemp"] = round(temp, 1)

        return hwinfo

    async def _async_fetch_filesystems(self) -> list[dict[str, Any]]:
        """Fetch FileSystemMgmt.enumerateFilesystems on the SMART interval and cache.

        On OMV, the filesystem enumeration runs ``blkid`` which probes every
        block device, keeping disks active and preventing spindown (Issue #134).
        The raw records are fetched at most once per CONF_SMART_INTERVAL seconds;
        between polls the cached records are returned so filesystem entities stay
        populated without issuing a new RPC.

        Returns:
            The (possibly cached) raw filesystem records.
        """
        options = self.config_entry.options
        interval = options.get(
            CONF_SMART_INTERVAL,
            options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        now = time.monotonic()
        if self._filesystem_last_poll is None or (now - self._filesystem_last_poll) >= interval:
            records = await self._fetch_or_empty("FileSystemMgmt", "enumerateFilesystems", collection="filesystem")
            if "filesystem" in self._degraded_collections:
                # Do not cache a failed fetch: retry on the next refresh (Issue #118).
                return []
            self._filesystem_cache = records
            self._filesystem_last_poll = now
            _LOGGER.debug("Filesystem inventory refreshed (interval=%ss)", interval)
        else:
            _LOGGER.debug(
                "Using cached filesystem inventory (%.0fs since last poll, interval=%ss)",
                now - self._filesystem_last_poll,
                interval,
            )
        return self._filesystem_cache

    async def _async_fetch_disk_inventory(self) -> list[dict[str, Any]]:
        """Fetch DiskMgmt.enumerateDevices on the SMART interval and cache.

        On OMV, DiskMgmt.enumerateDevices triggers smartctl via omv-engined,
        which keeps disks active and prevents spindown (Issue #115). The
        raw records are fetched at most once per CONF_SMART_INTERVAL seconds;
        between polls the cached records are returned so disk entities stay
        populated without issuing a new RPC.

        Returns:
            The (possibly cached) raw disk records.
        """
        options = self.config_entry.options
        interval = options.get(
            CONF_SMART_INTERVAL,
            options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        now = time.monotonic()
        if self._disk_inventory_last_poll is None or (now - self._disk_inventory_last_poll) >= interval:
            records = await self._fetch_or_empty("DiskMgmt", "enumerateDevices", collection="disk")
            if "disk" in self._degraded_collections:
                # Do not cache a failed fetch: retry on the next refresh (Issue #118).
                return []
            self._disk_inventory_cache = records
            self._disk_inventory_last_poll = now
            _LOGGER.debug("Disk inventory refreshed (interval=%ss)", interval)
        else:
            _LOGGER.debug(
                "Using cached disk inventory (%.0fs since last poll, interval=%ss)",
                now - self._disk_inventory_last_poll,
                interval,
            )
        return self._disk_inventory_cache

    async def _async_collect_smart(self, disks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Refresh SMART data on its own interval and apply it to the disks.

        SMART RPCs run ``smartctl``, which wakes disks from standby; polling them
        every scan interval prevents OMV's disk spin-down (Issue #41). They are
        therefore fetched at most once per ``CONF_SMART_INTERVAL`` seconds and
        cached, while the cached records/attributes are re-applied to the freshly
        enumerated disks on every cycle so SMART and temperature entities stay
        populated in between. When ``CONF_SMART_POLLING_DISABLED`` is set, no
        SMART RPC is ever issued and the disks keep no SMART/temperature fields.

        Args:
            disks: Normalized disk records for the current cycle (mutated in place).

        Returns:
            The cached SMART records (empty list when polling is disabled).
        """
        options = self.config_entry.options
        if options.get(CONF_SMART_POLLING_DISABLED, False):
            self._smart_records_cache = []
            self._smart_attributes_cache = {}
            self._smart_nvme_cache = {}
            _LOGGER.debug("SMART polling disabled via options; skipping fetch")
            return []

        interval = options.get(
            CONF_SMART_INTERVAL,
            options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        now = time.monotonic()
        if self._smart_last_poll is None or (now - self._smart_last_poll) >= interval:
            (
                self._smart_records_cache,
                self._smart_attributes_cache,
                self._smart_nvme_cache,
            ) = await self._async_fetch_smart(disks)
            self._smart_last_poll = now
            _LOGGER.debug("SMART data refreshed (interval=%ss)", interval)
        else:
            _LOGGER.debug(
                "Using cached SMART data (%.0fs since last poll, interval=%ss)",
                now - self._smart_last_poll,
                interval,
            )

        self._apply_smart_to_disks(
            disks,
            self._smart_records_cache,
            self._smart_attributes_cache,
            self._smart_nvme_cache,
        )
        return self._smart_records_cache

    async def _async_fetch_smart(
        self, disks: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Fetch SMART records, per-disk attributes and NVMe health via RPC.

        This issues the live SMART RPCs (``getListBg``/``getList``, per-disk
        ``getAttributes`` and, for NVMe devices, ``getExtendedInformation``),
        which spin disks up — call it only on the SMART poll cadence. It does
        not mutate the disk records.

        Args:
            disks: Normalized disk records used to decide which canonical device
                files to query for attributes.

        Returns:
            Tuple of ``(smart_records, attributes_by_canonical,
            nvme_health_by_canonical)``. The attribute maps are keyed by
            canonical device file; attribute values are raw values plus a
            ``<attrname>__value`` normalized column for the wear attributes,
            NVMe health maps are the output of :meth:`_parse_nvme_health`.
        """
        method = "getListBg" if self.omv_version >= 7 else "getList"
        params = {"start": 0, "limit": 100}
        # Use _fetch_optional so HTTP 500 / transient errors don't abort the full update
        response = await self._fetch_optional("Smart", method, params)

        if method == "getListBg" and not self._response_contains_records(response):
            _LOGGER.debug(
                "Smart.getListBg returned %s for OMV %s; falling back to Smart.getList",
                type(response).__name__,
                self.omv_version,
            )
            response = await self._fetch_optional("Smart", "getList", params)

        smart_records = self._records_from_response(response)

        attributes_by_canonical: dict[str, dict[str, Any]] = {}
        nvme_by_canonical: dict[str, dict[str, Any]] = {}
        for disk in disks:
            canonical = str(disk.get("canonicaldevicefile") or "")
            if (
                not canonical
                or str(disk.get("devicename") or "").startswith(("mmcblk", "sr", "bcache"))
                # Hotplug-capable SATA ports (e.g. Odroid HC4) report internal
                # ATA disks as hotpluggable — only pre-skip USB devices, which
                # rarely support SMART attributes (Issue #144 follow-up).
                or (disk.get("hotpluggable") and str(disk.get("disk_key") or "").startswith("usb-"))
                or disk.get("israid")
                or disk.get("is_logical")
                or disk.get("is_virtual")
            ):
                _LOGGER.debug(
                    "Skipping SMART attributes for %s (USB/removable/logical/virtual)",
                    canonical or disk.get("devicename"),
                )
                continue

            if str(disk.get("devicename") or "").startswith("nvme"):
                nvme_health = await self._async_fetch_nvme_health(canonical)
                if nvme_health:
                    nvme_by_canonical[canonical] = nvme_health

            if canonical in self._smart_no_attributes:
                _LOGGER.debug(
                    "Skipping SMART attributes for %s (previously failed, device not supported)",
                    canonical,
                )
                continue

            try:
                attributes = await self.api.async_call(
                    "Smart",
                    "getAttributes",
                    {"devicefile": canonical},
                    max_retries=0,
                )
            except (OMVApiError, OMVConnectionError) as err:
                _LOGGER.debug(
                    "SMART attributes unavailable for %s, skipping on future polls: %s",
                    canonical,
                    err,
                )
                self._smart_no_attributes.add(canonical)
                continue
            smart_attributes: dict[str, Any] = {}
            for attribute in self._records_from_response(attributes):
                attrname = attribute.get("attrname")
                if attrname not in _SMART_ATTRIBUTE_NAMES:
                    # Unknown vendor-specific name: fall back to the
                    # standardized numeric SMART ID (Issue #167).
                    attrname = _SMART_ATTRIBUTE_ID_ALIASES.get(attribute.get("id"))
                    if attrname is None:
                        continue
                raw_value = attribute.get("rawvalue", "unknown")
                if isinstance(raw_value, str) and " " in raw_value:
                    raw_value = raw_value.split(" ", 1)[0]
                smart_attributes[str(attrname)] = raw_value
                # Keep the normalized "value" column for the wear attributes —
                # SATA SSDs report remaining life there, not in the raw value.
                if attrname in _SMART_VALUE_ATTRIBUTE_NAMES and attribute.get("value") is not None:
                    smart_attributes[f"{attrname}__value"] = attribute.get("value")
            if smart_attributes:
                attributes_by_canonical[canonical] = smart_attributes

        return smart_records, attributes_by_canonical, nvme_by_canonical

    async def _async_fetch_nvme_health(self, canonical: str) -> dict[str, Any]:
        """Fetch and parse the NVMe health log for one device (Issue #54).

        OMV's ``Smart.getAttributes`` only parses the ATA attribute table, so
        NVMe wear/endurance values are read from the raw ``smartctl --xall``
        output returned by ``Smart.getExtendedInformation`` instead. Devices
        that fail permanently are skipped on all subsequent polls (same
        pattern as ``_smart_no_attributes``).

        Args:
            canonical: Canonical device file (e.g. ``/dev/nvme0n1``).

        Returns:
            Parsed NVMe health map (see :meth:`_parse_nvme_health`), or an
            empty dict when unavailable.
        """
        if canonical in self._smart_no_extended:
            _LOGGER.debug(
                "Skipping SMART extended information for %s (previously failed)",
                canonical,
            )
            return {}
        try:
            response = await self.api.async_call(
                "Smart",
                "getExtendedInformation",
                {"devicefile": canonical},
                max_retries=0,
            )
        except (OMVApiError, OMVConnectionError) as err:
            _LOGGER.debug(
                "SMART extended information unavailable for %s, skipping on future polls: %s",
                canonical,
                err,
            )
            self._smart_no_extended.add(canonical)
            return {}

        text = response if isinstance(response, str) else ""
        if isinstance(response, dict):
            for key in ("extendedinformation", "output", "result"):
                if isinstance(response.get(key), str):
                    text = response[key]
                    break
        return self._parse_nvme_health(text)

    @staticmethod
    def _parse_nvme_health(text: str) -> dict[str, Any]:
        """Parse the "SMART/Health Information (NVMe Log 0x02)" smartctl section.

        Pure text parser: tolerates thousands separators (``1,892,791,876``)
        and unit annotations (``[969 TB]``); lines that are absent simply do
        not produce a key.

        Args:
            text: Raw ``smartctl --xall`` output.

        Returns:
            Mapping with (a subset of) the keys ``available_spare``,
            ``available_spare_threshold``, ``percentage_used``,
            ``data_units_read``, ``data_units_written``, ``power_on_hours``,
            ``unsafe_shutdowns`` and ``media_errors``; numeric values as
            ``int``. Empty when the NVMe health section is missing.
        """
        health: dict[str, Any] = {}
        in_section = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("SMART/Health Information"):
                in_section = True
                continue
            if not in_section:
                continue
            if not stripped:
                break
            label, _, value = stripped.partition(":")
            key = _NVME_HEALTH_FIELDS.get(label.strip())
            if key is None:
                continue
            # Drop unit annotations like "[969 TB]" and separators: "98%",
            # "1,892,791,876 [969 TB]" -> "1892791876".
            numeric = value.split("[", 1)[0].strip().rstrip("%").replace(",", "").strip()
            if re.fullmatch(r"-?\d+", numeric):
                health[key] = int(numeric)
        return health

    def _apply_smart_to_disks(
        self,
        disks: list[dict[str, Any]],
        smart_records: list[dict[str, Any]],
        attributes_by_canonical: dict[str, dict[str, Any]],
        nvme_by_canonical: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Merge (cached or freshly fetched) SMART data into disk records.

        Pure with respect to the API — performs no RPC, so it is safe to call on
        every cycle to keep SMART/temperature entities populated between polls.
        Besides the raw SMART data this derives the unified wear/endurance
        fields ``wear_percent``, ``data_written_tb``, ``data_read_tb`` and
        ``nvme_health`` (Issue #54); fields stay absent when underivable.

        Args:
            disks: Normalized disk records to enrich in place.
            smart_records: Bulk SMART records (overall status, temperature).
            attributes_by_canonical: Per-canonical ``{attrname: rawvalue}`` maps.
            nvme_by_canonical: Per-canonical parsed NVMe health maps.
        """
        smart_by_key: dict[str, dict[str, Any]] = {}
        for record in smart_records:
            for key in self._disk_record_keys(record):
                smart_by_key[key] = record

        for disk in disks:
            smart_record = None
            for key in self._disk_record_keys(disk):
                smart_record = smart_by_key.get(key)
                if smart_record is not None:
                    break

            if smart_record is not None and not disk.get("is_virtual"):
                smart_temp = self._coerce_optional_float(smart_record.get("temperature"))
                if smart_temp:
                    disk["temperature"] = smart_temp
                disk["overallstatus"] = str(smart_record.get("overallstatus", disk.get("overallstatus", "unknown")))
                disk["smart_details"] = {
                    key: value
                    for key, value in smart_record.items()
                    if key not in {"devicename", "devicefile", "canonicaldevicefile"}
                }

            canonical = str(disk.get("canonicaldevicefile") or "")
            smart_attributes = attributes_by_canonical.get(canonical)
            if smart_attributes:
                for attrname, raw_value in smart_attributes.items():
                    disk[attrname] = raw_value
                disk["smart_attributes"] = dict(smart_attributes)

            nvme_health = (nvme_by_canonical or {}).get(canonical)
            if nvme_health:
                disk["nvme_health"] = dict(nvme_health)
            wear_percent = self._derive_wear_percent(disk)
            if wear_percent is not None:
                disk["wear_percent"] = wear_percent
            data_written_tb = self._derive_data_volume_tb(disk, "data_units_written", "Total_LBAs_Written")
            if data_written_tb is not None:
                disk["data_written_tb"] = data_written_tb
            data_read_tb = self._derive_data_volume_tb(disk, "data_units_read", "Total_LBAs_Read")
            if data_read_tb is not None:
                disk["data_read_tb"] = data_read_tb

    def _derive_wear_percent(self, disk: dict[str, Any]) -> float | None:
        """Derive a unified SSD/NVMe wear percentage (0 = new, 100 = worn out).

        Priority: NVMe ``Percentage Used`` from the health log; otherwise the
        ATA wear attributes, whose normalized value counts *remaining* life
        down from 100 (``100 - value``); finally ``Percent_Lifetime_Remain``'s
        raw value, which Micron drives report as percentage *used*.

        Args:
            disk: Enriched disk record.

        Returns:
            Wear percentage clamped to 0-100, or None when underivable.
        """
        nvme_health = disk.get("nvme_health")
        if isinstance(nvme_health, dict):
            percentage_used = self._smart_numeric(nvme_health.get("percentage_used"))
            if percentage_used is not None:
                return min(100.0, max(0.0, percentage_used))

        for attrname in ("Wear_Leveling_Count", "Media_Wearout_Indicator", "SSD_Life_Left"):
            remaining = self._smart_numeric(disk.get(f"{attrname}__value"))
            if remaining is not None:
                return min(100.0, max(0.0, 100.0 - remaining))

        used = self._smart_numeric(disk.get("Percent_Lifetime_Remain"))
        if used is not None:
            return min(100.0, max(0.0, used))
        return None

    def _derive_data_volume_tb(
        self,
        disk: dict[str, Any],
        nvme_key: str,
        ata_attribute: str,
    ) -> float | None:
        """Derive total data written/read in decimal terabytes.

        NVMe data units are 512 000-byte blocks (smartctl); ATA
        ``Total_LBAs_*`` raw values count 512-byte sectors.

        Args:
            disk: Enriched disk record.
            nvme_key: Key in ``disk["nvme_health"]`` (e.g. ``data_units_written``).
            ata_attribute: ATA attribute name (e.g. ``Total_LBAs_Written``).

        Returns:
            Terabytes rounded to 2 decimals, or None when unavailable.
        """
        nvme_health = disk.get("nvme_health")
        if isinstance(nvme_health, dict):
            units = self._smart_numeric(nvme_health.get(nvme_key))
            if units is not None:
                return round(units * _NVME_DATA_UNIT_BYTES / _BYTES_PER_TB, 2)

        lbas = self._smart_numeric(disk.get(ata_attribute))
        if lbas is not None:
            return round(lbas * _ATA_LBA_BYTES / _BYTES_PER_TB, 2)
        return None

    @staticmethod
    def _smart_numeric(value: Any) -> float | None:
        """Parse a SMART numeric value, treating non-numeric input as missing.

        Unlike ``_coerce_optional_float`` this returns None (not 0.0) for
        placeholders like ``"unknown"``, so absent attributes never fabricate
        a value; thousands separators are tolerated.

        Args:
            value: Raw attribute value (int, float or string).

        Returns:
            The numeric value, or None when not parseable.
        """
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, str):
            stripped = value.strip().replace(",", "")
            if re.fullmatch(r"-?\d+(?:\.\d+)?", stripped):
                return float(stripped)
        return None

    async def _async_get_gpu_info(self) -> dict[str, Any]:
        """Read Intel iGPU info from sysfs and apply spike filtering."""
        raw = await self.hass.async_add_executor_job(self._read_gpu_sysfs)
        if raw is None:
            return {}
        return self._apply_gpu_spike_filter(raw)

    def _read_gpu_sysfs(self) -> dict[str, Any] | None:
        """Read Intel GPU frequency from sysfs (blocking I/O, run in executor).

        Returns None when the sysfs paths are absent (no iGPU or HA is not
        running on the OMV host). Returns a dict with freq/load data otherwise.
        """
        try:
            cur_freq = int(Path(_GPU_CUR_FREQ_PATH).read_text().strip())
        except FileNotFoundError:
            _LOGGER.debug(
                "Intel GPU sysfs not present (%s) — GPU monitoring unavailable",
                _GPU_CUR_FREQ_PATH,
            )
            return None
        except (ValueError, OSError) as err:
            _LOGGER.debug("Could not read GPU current frequency: %s", err)
            return None

        max_freq: int | None = None
        try:
            max_freq = int(Path(_GPU_MAX_FREQ_PATH).read_text().strip())
        except (FileNotFoundError, ValueError, OSError) as err:
            _LOGGER.warning("Could not read GPU max frequency: %s", err)

        load_percent: float = 0.0
        if max_freq is not None and max_freq > 0:
            load_percent = round((cur_freq / max_freq) * 100, 1)

        return {
            "vendor": "intel",
            "model": "Intel Graphics",
            "cur_freq": cur_freq,
            "max_freq": max_freq,
            "load_percent": load_percent,
        }

    def _apply_gpu_spike_filter(self, gpu_raw: dict[str, Any]) -> dict[str, Any]:
        """Suppress single-cycle GPU load spikes; return the last stable reading.

        A non-zero load must persist for _GPU_CONFIRMATION_CYCLES consecutive
        updates before it is published, preventing momentary frequency bursts
        from causing the sensor value to flicker.  Zero-load readings always
        pass through immediately.
        """
        load = gpu_raw.get("load_percent") or 0.0
        if load > 0:
            self._gpu_load_counter += 1
        else:
            self._gpu_load_counter = 0

        if not self._last_stable_gpu or load == 0 or self._gpu_load_counter >= _GPU_CONFIRMATION_CYCLES:
            self._last_stable_gpu = gpu_raw
        else:
            _LOGGER.debug(
                "GPU load spike %.1f%% suppressed (counter=%d of %d needed)",
                load,
                self._gpu_load_counter,
                _GPU_CONFIRMATION_CYCLES,
            )

        return self._last_stable_gpu

    async def _fetch_or_empty(
        self,
        service: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        collection: str | None = None,
    ) -> Any:
        """Fetch data and return an empty collection on recoverable API failures.

        Args:
            service: OMV RPC service name.
            method: OMV RPC method name.
            params: Optional parameters to pass to the RPC call.
            collection: Name of the core inventory this call feeds. Recorded in
                :attr:`degraded_collections` when the call fails, so downstream
                consumers (the stale-registry cleanup, Issue #118) can tell an
                intentionally empty result apart from one an error collapsed
                to ``[]``.
        """
        try:
            return await self.api.async_call(service, method, params)
        except OMVApiError as err:
            _LOGGER.warning("Failed to fetch %s.%s: %s", service, method, err)
            if collection is not None:
                self._degraded_collections.add(collection)
            return []

    async def _fetch_optional(
        self,
        service: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        max_retries: int = 3,
        collection: str | None = None,
    ) -> Any:
        """Fetch optional plugin data and suppress plugin-specific failures.

        Args:
            service: OMV RPC service name.
            method: OMV RPC method name.
            params: Optional parameters to pass to the RPC call.
            max_retries: Forwarded to :meth:`OMVAPI.async_call`. Pass ``0`` for
                calls known to fail permanently on some setups (e.g. missing
                hardware sensors) so they neither retry with backoff nor log
                at ERROR on every poll (Issue #67).
            collection: Name of the inventory this call feeds. Only pass it
                when the caller already knows the plugin is active (e.g. the
                k3s service is enabled), so a failure really means the data is
                missing: it is then recorded in :attr:`degraded_collections`
                and the stale-registry cleanup is skipped (Issue #118).
        """
        try:
            return await self.api.async_call(service, method, params, max_retries=max_retries)
        except (OMVApiError, OMVConnectionError) as err:
            _LOGGER.debug(
                "Optional RPC unavailable or failed: %s.%s params=%s error=%s",
                service,
                method,
                params,
                err,
            )
            if collection is not None:
                self._degraded_collections.add(collection)
            return []

    async def _fetch_optional_background_json(
        self,
        service: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Resolve OMV background-task responses into parsed JSON payloads."""
        response = await self._fetch_optional(service, method, params)
        if response in (None, [], {}):
            return []
        if self._response_contains_records(response):
            return response

        filename = self._extract_background_filename(response)
        if not filename:
            # Handle inline output responses: OMV may return the command output
            # directly in an output/stdout field instead of a background task.
            inline_text = (
                self._extract_exec_output_text(response)
                if isinstance(response, dict)
                else (response if isinstance(response, str) else "")
            )
            if inline_text:
                parsed = self._parse_json_text(inline_text)
                if parsed is not None:
                    return parsed
            return response

        output = await self._async_read_exec_output(filename)
        if not output:
            return []

        parsed = self._parse_json_text(output)
        return parsed if parsed is not None else []

    async def _async_read_exec_output(self, filename: str) -> str:
        """Read one OMV background-task output file, polling briefly if needed."""
        output_text = ""
        for _attempt in range(6):
            response = await self._fetch_optional(
                "Exec",
                "getOutput",
                {"filename": filename, "pos": 0},
            )
            output_text = self._extract_exec_output_text(response)
            if output_text or not self._exec_output_is_running(response):
                return output_text
            await asyncio.sleep(0.2)
        return output_text

    def _extract_background_filename(self, response: Any) -> str:
        """Return an OMV background-task filename from a response payload."""
        if isinstance(response, str):
            stripped = response.strip()
            # JSON payloads start with { or [ - treat them as inline data, not paths.
            path_like = "/" in stripped or "." in stripped or "bgstatus" in stripped
            if stripped and not stripped.startswith(("{", "[")) and path_like:
                return self._sanitize_background_path(stripped)
            return ""

        if not isinstance(response, dict):
            return ""

        for key in ("filename", "file", "path", "bgstatusfile", "bgstatus"):
            value = response.get(key)
            if value not in (None, ""):
                return self._sanitize_background_path(str(value).strip())

        return ""

    @staticmethod
    def _sanitize_background_path(path: str) -> str:
        """Return the path if it is free of traversal sequences, otherwise empty string.

        Prevents a compromised or malicious OMV server from injecting paths
        like '../../etc/shadow' into Exec.getOutput calls (path traversal,
        OWASP A01/A03).
        """
        if ".." in PurePosixPath(path).parts:
            _LOGGER.warning(
                "Rejected suspicious background-task path %r (path traversal detected)",
                path,
            )
            return ""
        return path

    def _extract_exec_output_text(self, response: Any) -> str:
        """Extract the text payload from Exec.getOutput responses."""
        if isinstance(response, str):
            return response.strip()
        if not isinstance(response, dict):
            return ""

        for key in ("output", "stdout", "data", "text"):
            value = response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _exec_output_is_running(self, response: Any) -> bool:
        """Return whether Exec.getOutput indicates a still-running task."""
        if not isinstance(response, dict):
            return False
        for key in ("running", "isrunning", "inprogress"):
            if key in response:
                return self._coerce_bool(response.get(key))
        return False

    def _parse_json_text(self, value: str) -> Any:
        """Parse one JSON string and return None on failure.

        OMV background-task output (via Exec.getOutput) often prefixes the
        JSON payload with a shell command header such as
        ``export PATH=...; docker inspect <id> 2>&1``.
        We skip any leading non-JSON text by scanning for the first ``[`` or
        ``{`` character before attempting to parse.
        """
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass

        # Try to find the start of the JSON payload after shell boilerplate.
        json_start = -1
        for marker in ("[", "{"):
            pos = value.find(marker)
            if pos != -1 and (json_start == -1 or pos < json_start):
                json_start = pos

        if json_start > 0:
            try:
                return json.loads(value[json_start:])
            except json.JSONDecodeError:
                pass

        _LOGGER.debug("Failed to parse OMV JSON output: %s", value[:200])
        return None

    def _normalize_hwinfo(self, info: dict[str, Any]) -> dict[str, Any]:
        """Normalize the OMV system information payload."""
        mem_total = int(self._coerce_float(info.get("memTotal")))
        # Use the API's memUsed (= total - available), which excludes reclaimable
        # kernel cache/buffers. This matches what the OMV GUI displays and avoids
        # reporting 90%+ on systems (e.g. Pi) where the kernel aggressively caches.
        mem_used = int(self._coerce_float(info.get("memUsed")))
        uptime_raw = info.get("uptime", 0)
        uptime_seconds = self._parse_uptime_seconds(uptime_raw)
        available_updates = int(self._coerce_float(info.get("availablePkgUpdates", 0)))
        raw_load_average = info.get("loadAverage")
        load_average: dict[str, Any] = raw_load_average if isinstance(raw_load_average, dict) else {}

        cpu_model = str(info.get("cpuModelName") or info.get("cpuModel") or info.get("cpu") or "unknown")
        kernel = str(info.get("kernel") or info.get("utsname") or "unknown")

        return {
            "hostname": str(info.get("hostname", "unknown")),
            "version": str(info.get("version", "unknown")),
            "cpuUtilization": round(self._coerce_float(info.get("cpuUtilization")), 1),
            "cputemp": self._coerce_optional_float(info.get("cputemp")) or None,
            "memTotal": mem_total,
            "memUsed": mem_used,
            "memUsage": (round((mem_used / mem_total) * 100, 1) if mem_total else 0),
            "loadAverage": {
                "1min": self._coerce_float(load_average.get("1min")),
                "5min": self._coerce_float(load_average.get("5min")),
                "15min": self._coerce_float(load_average.get("15min")),
            },
            "uptime": uptime_raw,
            "uptimeEpoch": datetime.now(UTC) - timedelta(seconds=uptime_seconds),
            "configDirty": self._coerce_bool(info.get("configDirty")),
            "dirtyModules": list(info.get("dirtyModules") or []),
            "rebootRequired": self._coerce_bool(info.get("rebootRequired")),
            "availablePkgUpdates": available_updates,
            "pkgUpdatesAvailable": available_updates > 0,
            "cpuModel": cpu_model,
            "kernel": kernel,
        }

    def _normalize_filesystems(
        self,
        response: Any,
        disks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Normalize filesystem data and map them to disks when possible."""
        filesystems: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            filesystem_type = str(record.get("type", ""))
            if filesystem_type in {"swap", "iso9660"}:
                continue

            identifier = str(record.get("uuid") or record.get("devicefile") or "")
            if not identifier:
                continue

            size_bytes = self._coerce_float(record.get("size"))
            available_bytes = self._coerce_float(record.get("available"))
            used_bytes = max(0.0, size_bytes - available_bytes)
            percentage = round(self._coerce_float(record.get("percentage")), 1)
            devicename = str(
                record.get("devicename")
                or record.get("devicefile")
                or record.get("canonicaldevicefile")
                or record.get("parentdevicefile")
                or identifier
            )
            if devicename.startswith("mapper/"):
                devicename = devicename[len("mapper/") :]

            filesystem = {
                "uuid": identifier,
                "label": str(record.get("label") or devicename),
                "type": filesystem_type or "unknown",
                "mounted": self._coerce_bool(record.get("mounted")),
                "devicename": devicename,
                "devicefile": str(record.get("devicefile") or ""),
                "canonicaldevicefile": str(record.get("canonicaldevicefile") or ""),
                "parentdevicefile": str(record.get("parentdevicefile") or ""),
                "mountdir": str(record.get("mountdir") or record.get("mountpoint") or record.get("dir") or ""),
                "size": round(size_bytes / 1000000000, 1),
                "available": round(available_bytes / 1000000000, 1),
                "used": round(used_bytes / 1000000000, 1),
                "percentage": percentage,
                "free_percentage": round(max(0.0, 100.0 - percentage), 1),
                "_readonly": self._coerce_bool(record.get("_readonly")),
                "_used": self._coerce_bool(record.get("_used")),
                "propreadonly": self._coerce_bool(record.get("propreadonly")),
            }
            filesystem["disk_key"] = self._map_filesystem_to_disk(filesystem, disks)
            filesystems.append(filesystem)

        return filesystems

    def _normalize_services(self, response: Any) -> list[dict[str, Any]]:
        """Normalize OMV service status data."""
        services: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            name = str(record.get("name") or "")
            if not name:
                continue
            services.append(
                {
                    "name": name,
                    "title": str(record.get("title") or name),
                    "enabled": self._coerce_bool(record.get("enabled")),
                    "running": self._coerce_bool(record.get("running")),
                }
            )

        return services

    def _normalize_network(self, response: Any) -> list[dict[str, Any]]:
        """Normalize network interfaces and calculate transfer rates.

        Deduplicates by UUID so that OMV installations which return the same
        interface more than once (e.g. bonded interfaces or mis-configured
        enumerateDevices responses) do not produce duplicate HA entities.
        """
        network: list[dict[str, Any]] = []
        seen_uuids: set[str] = set()
        # update_interval is always set in __init__ — DataUpdateCoordinator just
        # types the attribute as optional for subclasses that don't poll on a timer.
        assert self.update_interval is not None
        interval_seconds = max(int(self.update_interval.total_seconds()), 1)
        raw_records = self._records_from_response(response)
        _LOGGER.debug("_normalize_network: received %d raw records", len(raw_records))

        for record in raw_records:
            if str(record.get("type") or "") == "loopback":
                _LOGGER.debug(
                    "_normalize_network: skipping loopback interface %s",
                    record.get("devicename"),
                )
                continue

            uuid = str(record.get("uuid") or record.get("devicename") or "")
            if not uuid:
                _LOGGER.debug(
                    "_normalize_network: skipping record without uuid/devicename: %s",
                    record,
                )
                continue

            if uuid in seen_uuids:
                _LOGGER.debug(
                    "_normalize_network: skipping duplicate interface uuid=%s devicename=%s",
                    uuid,
                    record.get("devicename"),
                )
                continue
            seen_uuids.add(uuid)

            raw_stats = record.get("stats")
            stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
            current_rx = self._coerce_float(stats.get("rx_bytes", stats.get("rx_packets", 0)))
            current_tx = self._coerce_float(stats.get("tx_bytes", stats.get("tx_packets", 0)))
            previous = self._network_counters.get(uuid)

            if previous is None:
                rx_rate = 0.0
                tx_rate = 0.0
            else:
                rx_rate = round(
                    max(0.0, current_rx - previous["rx"]) * 8 / interval_seconds / 1_000_000,
                    2,
                )
                tx_rate = round(
                    max(0.0, current_tx - previous["tx"]) * 8 / interval_seconds / 1_000_000,
                    2,
                )

            self._network_counters[uuid] = {"rx": current_rx, "tx": current_tx}
            entry = {
                "uuid": uuid,
                "devicename": str(record.get("devicename") or uuid),
                "type": str(record.get("type") or "unknown"),
                "method": str(record.get("method") or "unknown"),
                "address": str(record.get("address") or ""),
                "netmask": str(record.get("netmask") or ""),
                "gateway": str(record.get("gateway") or ""),
                "mtu": int(self._coerce_float(record.get("mtu"))),
                "link": self._coerce_bool(record.get("link")),
                "wol": self._coerce_bool(record.get("wol")),
                "mac": str(record.get("ether") or "").lower(),
                "rx": rx_rate,
                "tx": tx_rate,
            }
            _LOGGER.debug(
                "_normalize_network: added interface uuid=%s devicename=%s",
                uuid,
                entry["devicename"],
            )
            network.append(entry)

        _LOGGER.debug("_normalize_network: produced %d deduplicated interfaces", len(network))
        return network

    def _stable_disk_key(
        self,
        record: dict[str, Any],
        devicename: str,
        used_keys: set[str],
    ) -> str:
        """Return a stable disk identity key, preferring the by-id link.

        Issue #144: ``/dev/sdX`` is volatile across reboots, so a disk that
        moves from ``sdj`` to ``sdi`` would get a new identity and orphan its
        long-term statistics. The chain mirrors the Proxmox integration:
        ``/dev/disk/by-id`` link (WWN or serial+port) -> ``by-path`` ->
        hardware ``serialnumber`` -> ``devicename`` as the last resort. A
        candidate already claimed by another record (a USB controller sharing
        one serial across ports) must not collide, so it falls through to the
        next step.
        """
        links = record.get("devicelinks") or []
        for link in links:
            if "/by-id/" in link:
                candidate = link.rsplit("/", 1)[-1]
                if candidate and candidate not in used_keys:
                    return candidate
                break
        for link in links:
            if "/by-path/" in link:
                candidate = link.rsplit("/", 1)[-1]
                if candidate and candidate not in used_keys:
                    return candidate
                break
        serial = str(record.get("serialnumber") or "").strip()
        if serial and serial not in used_keys:
            return serial
        return devicename

    def _normalize_disks(self, response: Any) -> list[dict[str, Any]]:
        """Normalize disk inventory data.

        Deduplicates by devicename so that OMV installations which return the
        same physical device more than once do not produce duplicate HA entities.
        """
        disks: list[dict[str, Any]] = []
        seen_devicenames: set[str] = set()
        used_stable_keys: set[str] = set()
        raw_records = self._records_from_response(response)
        _LOGGER.debug("_normalize_disks: received %d raw records", len(raw_records))
        for record in raw_records:
            raw_devicename = str(record.get("devicename") or "")
            if not raw_devicename:
                continue
            # Normalize away /dev/ prefix so that OMV installations which return
            # "/dev/md0" instead of "md0" don't create duplicate disk entries when
            # _augment_disks_with_logical_storage later also finds "md0" via
            # filesystem records (Issue #27).
            devicename = self._normalize_device_reference(raw_devicename)
            if not devicename:
                continue
            if devicename in seen_devicenames:
                _LOGGER.debug(
                    "_normalize_disks: skipping duplicate disk devicename=%s (raw=%s)",
                    devicename,
                    raw_devicename,
                )
                continue
            if raw_devicename != devicename:
                _LOGGER.debug(
                    "_normalize_disks: normalized devicename %s -> %s",
                    raw_devicename,
                    devicename,
                )
            seen_devicenames.add(devicename)
            total_size_gb = self._coerce_storage_gb(record.get("size"))
            model = str(record.get("model") or "unknown")
            is_virtual = model.upper().startswith(("QEMU", "VMWARE", "VIRTUALBOX", "VBOX"))
            disk_key = self._stable_disk_key(record, devicename, used_stable_keys)
            used_stable_keys.add(disk_key)
            disk = {
                "disk_key": disk_key,
                "devicename": devicename,
                "canonicaldevicefile": str(record.get("canonicaldevicefile") or ""),
                "devicefile": str(record.get("devicefile") or ""),
                "size": record.get("size", "unknown"),
                "total_size_gb": total_size_gb or None,
                "vendor": str(record.get("vendor") or "unknown"),
                "model": model,
                "is_virtual": is_virtual,
                "description": str(record.get("description") or "unknown"),
                "raid_level": self._extract_raid_level(str(record.get("description") or "")),
                "serialnumber": str(record.get("serialnumber") or "unknown"),
                "israid": self._coerce_bool(record.get("israid")),
                "isroot": self._coerce_bool(record.get("isroot")),
                "isreadonly": self._coerce_bool(record.get("isreadonly")),
                "hotpluggable": self._coerce_bool(record.get("hotpluggable")),
                "temperature": self._coerce_optional_float(record.get("temperature")) or None,
                "overallstatus": str(record.get("overallstatus") or "unknown"),
                "used_size_gb": None,
                "free_size_gb": None,
                "used_percentage": None,
                "free_percentage": None,
                "storage_source": None,
                "storage_label": None,
                "is_logical": False,
            }
            for attribute in _SMART_ATTRIBUTE_NAMES:
                disk[attribute] = record.get(attribute, "unknown")
            disks.append(disk)

        return disks

    def _augment_disks_with_logical_storage(
        self,
        disks: list[dict[str, Any]],
        filesystem_response: Any,
    ) -> list[dict[str, Any]]:
        """Add synthetic logical devices like md arrays when OMV omits them."""
        # Normalize keys so that "/dev/md0" and "md0" both map to "md0",
        # preventing _normalize_disks from adding a duplicate synthetic entry
        # when the OMV API already returned the md device (Issue #27).
        known_disk_keys = {
            self._normalize_device_reference(disk.get("disk_key") or disk.get("devicename") or "")
            for disk in disks
            if isinstance(disk, dict)
        }

        for record in self._records_from_response(filesystem_response):
            logical_ref = self._find_logical_storage_reference(record)
            if not logical_ref or logical_ref in known_disk_keys:
                continue

            total_size_gb = self._coerce_storage_gb(record.get("size"))
            disk = {
                "disk_key": logical_ref,
                "devicename": logical_ref,
                "canonicaldevicefile": f"/dev/{logical_ref}",
                "devicefile": f"/dev/{logical_ref}",
                "size": self._format_storage_gb(total_size_gb),
                "total_size_gb": total_size_gb or None,
                "vendor": "OpenMediaVault",
                "model": "Linux MD RAID",
                "description": "Logical storage device",
                "raid_level": "unknown",
                "serialnumber": logical_ref,
                "israid": logical_ref.startswith("md"),
                "isroot": False,
                "isreadonly": False,
                "temperature": None,
                "overallstatus": "unknown",
                "used_size_gb": None,
                "free_size_gb": None,
                "used_percentage": None,
                "free_percentage": None,
                "storage_source": None,
                "storage_label": None,
                "is_logical": True,
            }
            for attribute in _SMART_ATTRIBUTE_NAMES:
                disk[attribute] = "unknown"
            disks.append(disk)
            known_disk_keys.add(logical_ref)

        return disks

    def _augment_disks_with_md_devices(
        self,
        disks: list[dict[str, Any]],
        response: Any,
    ) -> list[dict[str, Any]]:
        """Add md RAID devices that OMV 7 exposes only via MdMgmt."""
        known_disk_keys = {
            self._normalize_device_reference(disk.get("disk_key") or disk.get("devicename") or "")
            for disk in disks
            if isinstance(disk, dict)
        }

        for record in self._records_from_response(response):
            devicefile = str(record.get("devicefile") or record.get("canonicaldevicefile") or "")
            raid_device = self._normalize_device_reference(devicefile)
            if not raid_device or not raid_device.startswith("md") or raid_device in known_disk_keys:
                continue

            member_disks: list[str] = []
            for member in record.get("devices", []):
                normalized_member = self._normalize_device_reference(member)
                if normalized_member and normalized_member not in member_disks:
                    member_disks.append(normalized_member)

            total_size_gb = self._coerce_storage_gb(record.get("size"))
            description = str(record.get("description") or "Software RAID device")
            disk = {
                "disk_key": raid_device,
                "devicename": raid_device,
                "canonicaldevicefile": devicefile or f"/dev/{raid_device}",
                "devicefile": devicefile or f"/dev/{raid_device}",
                "size": record.get("size", "unknown"),
                "total_size_gb": total_size_gb or None,
                "vendor": "OpenMediaVault",
                "model": "Linux MD RAID",
                "description": description,
                "raid_level": str(record.get("level") or "") or self._extract_raid_level(description),
                "serialnumber": str(record.get("uuid") or raid_device),
                "israid": True,
                "isroot": False,
                "isreadonly": False,
                "hotpluggable": False,
                "temperature": None,
                "overallstatus": str(record.get("state") or "unknown"),
                "used_size_gb": None,
                "free_size_gb": None,
                "used_percentage": None,
                "free_percentage": None,
                "storage_source": None,
                "storage_label": None,
                "is_logical": True,
                "raid_member_disks": member_disks,
            }
            for attribute in _SMART_ATTRIBUTE_NAMES:
                disk[attribute] = "unknown"
            disks.append(disk)
            known_disk_keys.add(raid_device)
            _LOGGER.debug(
                "_augment_disks_with_md_devices: added md device=%s members=%s",
                raid_device,
                member_disks,
            )

        return disks

    def _find_logical_storage_reference(self, record: dict[str, Any]) -> str | None:
        """Return a logical storage reference derived from filesystem payloads."""
        for value in (
            record.get("parentdevicefile"),
            record.get("canonicaldevicefile"),
            record.get("devicefile"),
            record.get("devicename"),
        ):
            normalized = self._normalize_device_reference(value)
            if self._is_logical_storage_device(normalized):
                return normalized
        return None

    def _is_logical_storage_device(self, value: str) -> bool:
        """Return whether a normalized device reference is a logical storage device."""
        return bool(value) and value.startswith("md")

    def _normalize_raids(self, disks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Build RAID records from OMV disk inventory - deduplicated by device.

        Issue #27: Previously created duplicate RAID records when md raids had multiple
        member disks (e.g., md0 with sda+sdb would create 2 RAID entries). Now groups
        all member disks under a single RAID device record.
        """
        raids_by_device: dict[str, dict[str, Any]] = {}
        _LOGGER.debug("_normalize_raids: processing %d disk records", len(disks))

        for disk in disks:
            if not isinstance(disk, dict) or not disk.get("israid"):
                continue

            # Extract the RAID device name (md0, md1, etc.) - not the member disk
            raid_device = self._extract_raid_device(disk)
            if not raid_device:
                _LOGGER.debug(
                    "_normalize_raids: could not extract RAID device for disk=%s description=%s canonicaldevicefile=%s",
                    disk.get("disk_key"),
                    disk.get("description"),
                    disk.get("canonicaldevicefile"),
                )
                continue

            # Only create one record per RAID device (not per member disk)
            if raid_device not in raids_by_device:
                _LOGGER.debug(
                    "_normalize_raids: new RAID device=%s from member disk=%s",
                    raid_device,
                    disk.get("disk_key"),
                )
                explicit_members = disk.get("raid_member_disks")
                if not isinstance(explicit_members, list):
                    explicit_members = []
                raids_by_device[raid_device] = {
                    "device": raid_device,
                    "devicefile": str(
                        disk.get("canonicaldevicefile") or disk.get("devicefile") or f"/dev/{raid_device}"
                    ),
                    "disk_key": raid_device,  # Use RAID device, not member disk
                    "state": "active",
                    "level": self._extract_raid_level(str(disk.get("description") or "")),
                    "health": self._raid_health_from_disk(disk),
                    "health_indicator": "",
                    "action_percent": None,
                    "member_disks": [str(member) for member in explicit_members if isinstance(member, str) and member],
                }

            explicit_members = disk.get("raid_member_disks")
            if isinstance(explicit_members, list) and explicit_members:
                for member in explicit_members:
                    if not isinstance(member, str) or not member:
                        continue
                    if member not in raids_by_device[raid_device]["member_disks"]:
                        raids_by_device[raid_device]["member_disks"].append(member)
                continue

            # Track which physical disk is a member of this RAID. Without the
            # md plugin the synthetic array record has no member list — the
            # array itself must not end up as its own member (Issue #144).
            member_key = str(disk.get("disk_key") or disk.get("devicename") or "")
            if (
                member_key
                and member_key != raid_device
                and member_key not in raids_by_device[raid_device]["member_disks"]
            ):
                _LOGGER.debug(
                    "_normalize_raids: adding member disk=%s to RAID device=%s",
                    member_key,
                    raid_device,
                )
                raids_by_device[raid_device]["member_disks"].append(member_key)

        _LOGGER.debug(
            "_normalize_raids: produced %d deduplicated RAID records: %s",
            len(raids_by_device),
            list(raids_by_device.keys()),
        )
        return list(raids_by_device.values())

    def _extract_raid_device(self, disk: dict[str, Any]) -> str | None:
        """Extract RAID device name (md0, md1, etc.) from disk record.

        Priority:
        1. Direct fields: raid_device, md, mdadm, md_device
        2. Parse from description: "RAID 1 (md0)" → "md0"
        3. Parse from canonicaldevicefile: "/dev/md0" → "md0"
        """
        if not isinstance(disk, dict):
            return None

        # Try direct OMV fields first
        for field in ("raid_device", "md", "mdadm", "md_device"):
            value = disk.get(field)
            if isinstance(value, str) and value:
                return value

        # Extract from description: "RAID 1 (md0)" → "md0"
        description = str(disk.get("description") or "")
        if description:
            match = re.search(r"\(?(md\d+)\)?", description, re.IGNORECASE)
            if match:
                return match.group(1)

        # Extract from canonicaldevicefile: "/dev/md0" → "md0"
        devicefile = str(disk.get("canonicaldevicefile") or "")
        if "/dev/md" in devicefile:
            return devicefile.split("/")[-1]

        return None

    def _normalize_zfs_pools(
        self,
        response: Any,
        filesystems: list[dict[str, Any]],
        disks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Normalize ZFS pools and map them to their owning storage device."""
        pools: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            name = str(record.get("name") or "")
            if not name:
                continue

            mountpoint = str(record.get("mountpoint") or "")
            size_gb = self._coerce_storage_gb(record.get("size"))
            alloc_gb = self._coerce_storage_gb(record.get("alloc"))
            free_gb = self._coerce_storage_gb(record.get("free") or record.get("available"))
            capacity = round(self._coerce_float(record.get("capacity")), 1)
            if not alloc_gb and size_gb and free_gb:
                alloc_gb = round(max(0.0, size_gb - free_gb), 1)
            if not free_gb and size_gb and alloc_gb:
                free_gb = round(max(0.0, size_gb - alloc_gb), 1)

            pool = dict(record)
            pool.update(
                {
                    "name": name,
                    "mountpoint": mountpoint,
                    "size": size_gb or record.get("size"),
                    "alloc": alloc_gb or record.get("alloc"),
                    "free": free_gb or record.get("free"),
                    "available": free_gb or self._coerce_storage_gb(record.get("available")),
                    "capacity": capacity or record.get("capacity"),
                    "disk_key": self._map_zfs_pool_to_disk(
                        mountpoint,
                        name,
                        filesystems,
                        disks,
                        record,
                    ),
                }
            )
            pools.append(pool)

        # OMV 8's listPools returns one record per tree level (pool + all
        # datasets), not just top-level pools (Issue #113). A record is a
        # true pool if its mountpoint is NOT a strict subpath of any other
        # record's mountpoint — i.e. no other record is its parent.
        mountpoints = [p["mountpoint"].rstrip("/") for p in pools if p.get("mountpoint")]
        filtered: list[dict[str, Any]] = []
        for pool in pools:
            mp = pool.get("mountpoint", "").rstrip("/")
            if not mp:
                filtered.append(pool)
                continue
            has_parent = any(other != mp and mp.startswith(other + "/") for other in mountpoints)
            if not has_parent:
                filtered.append(pool)
        return filtered

    def _normalize_zfs_datasets(self, response: Any) -> list[dict[str, Any]]:
        """Normalize zfs.listDatasets records into stable dataset entries.

        Only ``Filesystem`` and ``Volume`` objects are kept — the tree
        response can also carry pools and snapshots. The stable key is the
        full dataset ``path`` (e.g. ``tank/media``), never the OMV8 tree
        ``id`` (``root/pool-…`` style), which differs between OMV 7 and 8.

        A record whose path contains no ``/`` is the pool's root dataset
        (e.g. ``pool1``) — it is the pool itself, not a dataset under it,
        and is suppressed to avoid creating a duplicate device (Issue #113).

        Args:
            response: Raw response from ``zfs.listDatasets``. The plugin may
                be absent, in which case ``_fetch_optional`` yields an empty
                response and this returns ``[]``.

        Returns:
            List of dataset dicts with ``dataset_key`` (= full path),
            ``name``, ``path``, ``pool`` (first path segment), ``used_gb``/
            ``available_gb``/``total_gb`` (GB), ``mountpoint``, ``type``,
            ``compression`` and ``encrypted``.
        """
        datasets: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            dataset_type = str(record.get("type") or "")
            if dataset_type not in ("Filesystem", "Volume"):
                continue
            path = str(record.get("path") or record.get("name") or "")
            if not path:
                continue
            # The pool's own root dataset (path == pool name, no slash) is
            # not a dataset under the pool — suppress it (Issue #113).
            if "/" not in path:
                continue
            used_gb = self._coerce_storage_gb(record.get("used"))
            available_gb = self._coerce_storage_gb(record.get("available"))
            total_gb = round(used_gb + available_gb, 1) if used_gb is not None and available_gb is not None else None
            datasets.append(
                {
                    "dataset_key": path,
                    "name": str(record.get("name") or path),
                    "path": path,
                    "pool": path.split("/")[0],
                    "used_gb": used_gb,
                    "available_gb": available_gb,
                    "total_gb": total_gb,
                    "mountpoint": str(record.get("mountpoint") or ""),
                    "type": dataset_type,
                    "compression": str(record.get("compression") or ""),
                    "encrypted": self._coerce_bool(record.get("encryption")),
                }
            )
        return datasets

    def _normalize_zfs_snapshots(self, response: Any) -> dict[str, int]:
        """Aggregate zfs.getAllSnapshots records into per-pool counts.

        Snapshot inventories can hold thousands of entries, so they are
        never exposed as individual entities — only a count per pool.

        Args:
            response: Raw response from ``zfs.getAllSnapshots``. The plugin
                may be absent, in which case ``_fetch_optional`` yields an
                empty response and this returns ``{}``.

        Returns:
            Mapping of plain pool name to snapshot count. Root-dataset
            snapshots like ``tank@first`` count towards pool ``tank``.
        """
        counts: dict[str, int] = {}
        for record in self._records_from_response(response):
            if str(record.get("type") or "") != "Snapshot":
                continue
            path = str(record.get("path") or record.get("name") or "")
            if not path:
                continue
            pool = path.split("/")[0].split("@")[0]
            if not pool:
                continue
            counts[pool] = counts.get(pool, 0) + 1
        return counts

    def _normalize_kvm(self, response: Any) -> list[dict[str, Any]]:
        """Normalize Kvm.getVmList records into stable VM entries.

        The real ``openmediavault-kvm`` payload (see the plugin source,
        ``usr/share/openmediavault/engined/rpc/kvm.inc``) carries ``vmname``
        instead of ``name``/``uuid``, ``mem`` in bytes, ``cpu`` as the vCPU
        count, a virsh ``state`` such as ``"shut off"``, plus ``virttype``
        (``"vm"``/``"lxc"``) and ``vncport``/``spiceport`` strings that
        ``Kvm.doCommand`` expects back. Legacy-shaped records
        (``uuid``/``name``/``memory``/``vcpu``) keep working as fallbacks.

        Args:
            response: Raw response from ``Kvm.getVmList``. The
                ``openmediavault-kvm`` plugin may not be installed, in which
                case ``_fetch_optional`` yields an empty response and this
                returns ``[]``.

        Returns:
            List of VM dicts with ``vm_key`` (the libvirt VM name — unique
            per host), ``uuid``, ``name``, ``state`` (lower-cased, spaces
            replaced with underscores), ``running``, ``autostart``,
            ``virttype``, and ``vncport``/``spiceport``. The optional
            ``memory`` (MiB)/``vcpu`` fields are included only when present
            in the source payload.
        """
        vms: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            vm_key = str(record.get("vmname") or record.get("uuid") or record.get("name") or "")
            if not vm_key:
                continue
            state = str(record.get("state") or "").strip().lower().replace(" ", "_")
            vm: dict[str, Any] = {
                "vm_key": vm_key,
                "uuid": str(record.get("uuid") or ""),
                "name": str(record.get("vmname") or record.get("name") or vm_key),
                "state": state or "unknown",
                "running": state == "running",
                "autostart": self._coerce_bool(record.get("autostart")),
                "virttype": str(record.get("virttype") or "vm"),
                "vncport": str(record.get("vncport") or "n/a"),
                "spiceport": str(record.get("spiceport") or "n/a"),
            }
            mem_bytes = self._coerce_optional_float(record.get("mem"))
            if mem_bytes is not None:
                vm["memory"] = round(mem_bytes / 1024 / 1024)
            else:
                memory = self._coerce_optional_float(record.get("memory"))
                if memory is not None:
                    vm["memory"] = memory
            vcpu = self._coerce_optional_float(
                record.get("cpu") if record.get("cpu") is not None else record.get("vcpu")
            )
            if vcpu is not None:
                vm["vcpu"] = vcpu
            vms.append(vm)
        return vms

    def _normalize_tempmon(self, response: Any) -> list[dict[str, Any]]:
        """Normalize openmediavault-tempmon sensor list into coordinator records.

        Args:
            response: Raw response from TempMon.getSensorsList.

        Returns:
            List of sensor dicts with sensor_key, name, widgetgroup, and temperature.
        """
        result: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            uuid = str(record.get("uuid") or "")
            if not uuid:
                continue
            raw_temp = str(record.get("currenttemp") or "").strip()
            temp: float | None = None
            if raw_temp and raw_temp != "-":
                temp = self._coerce_optional_float(raw_temp.replace("°C", "").replace("°", "").strip())
            result.append(
                {
                    "sensor_key": uuid,
                    "name": str(record.get("name") or uuid),
                    "widgetgroup": str(record.get("widgetgroup") or ""),
                    "temperature": temp,
                }
            )
        return result

    def _normalize_nut(self, response: Any) -> dict[str, Any]:
        """Parse the Nut.getStats plain-string response into UPS metrics.

        ``Nut.getStats`` (openmediavault-nut) returns a plain string: either
        raw ``upsc`` output (``key: value`` lines such as ``battery.charge``)
        or a gettext-localized "Service disabled" message. Because the
        disabled message text depends on the server locale, any response
        without at least one parsable dotted ``key: value`` line is treated
        as disabled.

        Args:
            response: Raw response from Nut.getStats (string when the plugin
                is installed, ``[]`` when the RPC is unavailable).

        Returns:
            Dict with battery_charge, battery_runtime, load, status,
            on_battery, model, and the raw key/value map — or an empty dict
            when the UPS service is absent or disabled.
        """
        if not isinstance(response, str):
            return {}
        stats: dict[str, str] = {}
        for line in response.splitlines():
            key, sep, value = line.partition(":")
            key = key.strip()
            if not sep or "." not in key:
                continue
            stats[key] = value.strip()
        if not stats:
            return {}
        status = str(stats.get("ups.status") or "")
        return {
            "battery_charge": self._coerce_optional_float(stats.get("battery.charge")),
            "battery_runtime": self._coerce_optional_float(stats.get("battery.runtime")),
            "load": self._coerce_optional_float(stats.get("ups.load")),
            "status": status,
            "on_battery": "OB" in status.split(),
            "model": str(stats.get("device.model") or stats.get("ups.model") or ""),
            "raw": stats,
        }

    def _normalize_rsync(self, response: Any) -> list[dict[str, Any]]:
        """Normalize Rsync.getList job records.

        Args:
            response: Raw response from Rsync.getList (list of job records,
                or ``[]`` when the RPC is unavailable).

        Returns:
            List of rsync job dicts with a stable ``rsync_key`` (the job
            uuid), a display ``name`` (comment, falling back to
            "src → dest", falling back to the uuid), ``enabled``, ``type``,
            ``mode``, ``srcname``, ``destname`` and the cron ``schedule``
            string.
        """
        jobs: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            uuid = str(record.get("uuid") or "")
            if not uuid:
                continue
            srcname = str(record.get("srcname") or "")
            destname = str(record.get("destname") or "")
            name = str(record.get("comment") or "").strip()
            if not name and srcname and destname:
                name = f"{srcname} → {destname}"
            if not name:
                name = uuid
            schedule = " ".join(
                str(record.get(field, "*")) for field in ("minute", "hour", "dayofmonth", "month", "dayofweek")
            )
            jobs.append(
                {
                    "rsync_key": uuid,
                    "uuid": uuid,
                    "name": name,
                    "enabled": self._coerce_bool(record.get("enable")),
                    "type": str(record.get("type") or ""),
                    "mode": str(record.get("mode") or ""),
                    "srcname": srcname,
                    "destname": destname,
                    "schedule": schedule,
                }
            )
        return jobs

    def _normalize_cron(self, response: Any) -> list[dict[str, Any]]:
        """Normalize Cron.getList user-defined job records.

        Args:
            response: Raw response from Cron.getList (list of job records,
                or ``[]`` when the RPC fails).

        Returns:
            List of cron job dicts with a stable ``cron_key`` (the job uuid),
            a display ``name`` (comment, falling back to a shortened
            command, falling back to the uuid), ``enabled``, ``command``,
            ``username`` and the cron ``schedule`` string.
        """
        jobs: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            uuid = str(record.get("uuid") or "")
            if not uuid:
                continue
            command = str(record.get("command") or "")
            name = str(record.get("comment") or "").strip()
            if not name and command:
                name = command if len(command) <= 40 else f"{command[:37]}..."
            if not name:
                name = uuid
            schedule = " ".join(
                str(record.get(field, "*")) for field in ("minute", "hour", "dayofmonth", "month", "dayofweek")
            )
            jobs.append(
                {
                    "cron_key": uuid,
                    "uuid": uuid,
                    "name": name,
                    "enabled": self._coerce_bool(record.get("enable")),
                    "command": command,
                    "username": str(record.get("username") or ""),
                    "schedule": schedule,
                }
            )
        return jobs

    async def _async_collect_k8s_workloads(self, services: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fetch and normalize Kubernetes workloads from the openmediavault-k8s plugin.

        Gated on the ``k3s`` service: when it is absent or disabled no Kubectl
        RPC is issued at all. Otherwise one ``Kubectl.getList`` call returns
        all Deployments/StatefulSets/DaemonSets plus their pods, a second one
        the PodMetrics from metrics-server (separate, so a missing
        metrics-server only blanks CPU/memory), and node allocatable CPU comes
        from :meth:`_async_fetch_k8s_nodes`'s cache. A failed workload fetch is
        recorded as the degraded ``k8s_workloads`` collection so the registry
        cleanup does not prune still-existing workloads (Issue #118).

        Args:
            services: Normalized (unfiltered) OMV service records.

        Returns:
            Normalized workload records (see :meth:`_normalize_k8s_workloads`),
            or ``[]`` when Kubernetes is unavailable or the fetch failed.
        """
        if not self._has_k8s_service(services):
            _LOGGER.debug("Kubernetes (k3s) service absent or disabled; skipping Kubectl RPCs")
            return []
        raw_objects = await self._fetch_optional(
            "Kubectl",
            "getList",
            _K8S_WORKLOAD_LIST_PARAMS,
            collection="k8s_workloads",
        )
        if "k8s_workloads" in self._degraded_collections:
            return []
        raw_metrics = await self._fetch_optional("Kubectl", "getList", _K8S_POD_METRICS_LIST_PARAMS)
        raw_nodes = await self._async_fetch_k8s_nodes()
        return self._normalize_k8s_workloads(raw_objects, raw_metrics, raw_nodes)

    async def _async_fetch_k8s_nodes(self) -> list[dict[str, Any]]:
        """Return Kubernetes node records, refreshed every ``_K8S_NODES_REFRESH_MULTIPLIER`` cycles.

        Node allocatable CPU is only the denominator of the workload CPU
        percentage and practically never changes, so ``Kubectl.getList
        {"type": "nodes"}`` runs on the first cycle, whenever the cache is
        empty (e.g. after a failed fetch), and then once per
        ``_K8S_NODES_REFRESH_MULTIPLIER`` cycles. A failed refresh keeps the
        previous cache.

        Returns:
            The (possibly cached) raw node records.
        """
        self._k8s_nodes_counter += 1
        if self._k8s_nodes_cache and self._k8s_nodes_counter < _K8S_NODES_REFRESH_MULTIPLIER:
            _LOGGER.debug("Using cached Kubernetes node list (cycle %d)", self._k8s_nodes_counter)
            return self._k8s_nodes_cache
        records = self._records_from_response(await self._fetch_optional("Kubectl", "getList", _K8S_NODE_LIST_PARAMS))
        self._k8s_nodes_counter = 0
        if records:
            self._k8s_nodes_cache = records
            _LOGGER.debug("Kubernetes node list refreshed (%d nodes)", len(records))
        return self._k8s_nodes_cache

    def _normalize_k8s_workloads(
        self,
        raw_objects: Any,
        raw_metrics: Any,
        raw_nodes: Any,
    ) -> list[dict[str, Any]]:
        """Normalize Kubectl.getList payloads into one record per workload controller.

        Pure: no RPC, no state. Pods are attached to their workload through
        ``metadata.ownerReferences`` without any extra RPC — a ``ReplicaSet``
        owner ``<deploy>-<pod-template-hash>`` maps to Deployment
        ``<deploy>``, ``StatefulSet``/``DaemonSet`` owners map directly, and
        every other owner (Job, CronJob, Node, none) is ignored.

        Args:
            raw_objects: ``Kubectl.getList`` response for
                ``deployments,statefulsets,daemonsets,pods``.
            raw_metrics: ``Kubectl.getList`` response for
                ``pods.metrics.k8s.io`` (``[]`` when metrics-server is absent).
            raw_nodes: Node records (``Kubectl.getList`` for ``nodes``).

        Returns:
            Workload dicts sorted by ``workload_key``
            (``"<namespace>/<kind_lower>/<name>"``) with ``namespace``,
            ``name``, ``kind``, ``images`` (sorted, unique), ``desired``,
            ``ready``, ``available``, ``updated``, ``state`` (one of
            :data:`K8S_WORKLOAD_STATES`), ``pods`` (sorted pod dicts with
            ``name``, ``phase``, ``ready``, ``restarts``, ``terminating``,
            ``grace_period``), ``restarts`` (sum over non-terminating pods),
            ``cpu_millicores``/``memory_mib`` (``None`` when no pod has a
            metrics record) and ``cpu_percent`` (of the summed node
            allocatable CPU; ``None`` when either side is unknown).
        """
        controllers: list[dict[str, Any]] = []
        pods_by_owner: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for record in self._records_from_response(raw_objects):
            kind = str(record.get("kind") or "")
            if kind in _K8S_WORKLOAD_KINDS:
                controllers.append(record)
            elif kind == "Pod":
                owner = self._k8s_pod_owner(self._k8s_mapping(record.get("metadata")))
                if owner is not None:
                    pods_by_owner.setdefault(owner, []).append(record)

        usage_by_pod = self._k8s_pod_usage(raw_metrics)
        allocatable_millicores = self._k8s_allocatable_millicores(raw_nodes)

        workloads: list[dict[str, Any]] = []
        for record in controllers:
            kind = str(record.get("kind") or "")
            metadata = self._k8s_mapping(record.get("metadata"))
            spec = self._k8s_mapping(record.get("spec"))
            status = self._k8s_mapping(record.get("status"))
            namespace = str(metadata.get("namespace") or "")
            name = str(metadata.get("name") or "")
            if not namespace or not name:
                continue

            if kind == "DaemonSet":
                desired = self._k8s_count(status.get("desiredNumberScheduled"))
                ready = self._k8s_count(status.get("numberReady"))
                available = self._k8s_count(status.get("numberAvailable"))
                updated = self._k8s_count(status.get("updatedNumberScheduled"))
            else:
                desired = self._k8s_count(spec.get("replicas"), 1)
                ready = self._k8s_count(status.get("readyReplicas"))
                available = self._k8s_count(status.get("availableReplicas"))
                updated = self._k8s_count(status.get("updatedReplicas"))

            template_spec = self._k8s_mapping(self._k8s_mapping(spec.get("template")).get("spec"))
            containers = template_spec.get("containers")
            images = sorted(
                {
                    str(container["image"])
                    for container in (containers if isinstance(containers, list) else [])
                    if isinstance(container, dict) and container.get("image")
                }
            )

            pods = sorted(
                (self._normalize_k8s_pod(pod) for pod in pods_by_owner.get((namespace, kind, name), [])),
                key=lambda pod: str(pod["name"]),
            )

            cpu_cores: float | None = None
            memory_bytes: float | None = None
            for pod in pods:
                pod_cpu, pod_memory = usage_by_pod.get((namespace, str(pod["name"])), (None, None))
                if pod_cpu is not None:
                    cpu_cores = (cpu_cores or 0.0) + pod_cpu
                if pod_memory is not None:
                    memory_bytes = (memory_bytes or 0.0) + pod_memory
            cpu_millicores = cpu_cores * 1000 if cpu_cores is not None else None
            cpu_percent = (
                round(cpu_millicores / allocatable_millicores * 100, 2)
                if cpu_millicores is not None and allocatable_millicores
                else None
            )

            workloads.append(
                {
                    "workload_key": f"{namespace}/{kind.lower()}/{name}",
                    "namespace": namespace,
                    "name": name,
                    "kind": kind,
                    "images": images,
                    "desired": desired,
                    "ready": ready,
                    "available": available,
                    "updated": updated,
                    "state": self._k8s_workload_state(desired, ready, updated),
                    "pods": pods,
                    "restarts": sum(int(pod["restarts"]) for pod in pods if not pod["terminating"]),
                    "cpu_millicores": round(cpu_millicores, 1) if cpu_millicores is not None else None,
                    "memory_mib": round(memory_bytes / _BYTES_PER_MIB, 1) if memory_bytes is not None else None,
                    "cpu_percent": cpu_percent,
                }
            )

        return sorted(workloads, key=lambda workload: str(workload["workload_key"]))

    def _normalize_k8s_pod(self, record: dict[str, Any]) -> dict[str, Any]:
        """Reduce one raw Kubernetes pod object to the fields the integration exposes.

        Args:
            record: Raw ``Pod`` object from ``Kubectl.getList``.

        Returns:
            Dict with ``name``, ``phase``, ``ready`` (all containers ready),
            ``restarts`` (sum of ``containerStatuses[].restartCount``),
            ``terminating`` (``metadata.deletionTimestamp`` set) and
            ``grace_period`` (``spec.terminationGracePeriodSeconds``,
            default 30).
        """
        metadata = self._k8s_mapping(record.get("metadata"))
        spec = self._k8s_mapping(record.get("spec"))
        status = self._k8s_mapping(record.get("status"))
        raw_statuses = status.get("containerStatuses")
        container_statuses = (
            [item for item in raw_statuses if isinstance(item, dict)] if isinstance(raw_statuses, list) else []
        )
        return {
            "name": str(metadata.get("name") or ""),
            "phase": str(status.get("phase") or "Unknown"),
            "ready": bool(container_statuses)
            and all(self._coerce_bool(item.get("ready")) for item in container_statuses),
            "restarts": sum(self._k8s_count(item.get("restartCount")) for item in container_statuses),
            "terminating": metadata.get("deletionTimestamp") not in (None, ""),
            "grace_period": self._k8s_count(spec.get("terminationGracePeriodSeconds"), _K8S_DEFAULT_GRACE_PERIOD),
        }

    def _k8s_pod_owner(self, metadata: dict[str, Any]) -> tuple[str, str, str] | None:
        """Map a pod to the workload controller that owns it.

        Args:
            metadata: The pod's ``metadata`` mapping.

        Returns:
            ``(namespace, kind, name)`` of the owning Deployment, StatefulSet
            or DaemonSet, or ``None`` for pods owned by anything else (Job,
            CronJob, Node) or by nothing.
        """
        references = metadata.get("ownerReferences")
        if not isinstance(references, list):
            return None
        candidates = [reference for reference in references if isinstance(reference, dict)]
        if not candidates:
            return None
        reference = next((item for item in candidates if item.get("controller")), candidates[0])
        namespace = str(metadata.get("namespace") or "")
        kind = str(reference.get("kind") or "")
        name = str(reference.get("name") or "")
        if not name:
            return None
        if kind == "ReplicaSet":
            template_hash = str(self._k8s_mapping(metadata.get("labels")).get("pod-template-hash") or "")
            if template_hash and name.endswith(f"-{template_hash}"):
                return (namespace, "Deployment", name[: -len(template_hash) - 1])
            if "-" in name:
                return (namespace, "Deployment", name.rsplit("-", 1)[0])
            return None
        if kind in ("StatefulSet", "DaemonSet"):
            return (namespace, kind, name)
        return None

    def _k8s_pod_usage(self, raw_metrics: Any) -> dict[tuple[str, str], tuple[float | None, float | None]]:
        """Sum PodMetrics container usage per pod.

        Args:
            raw_metrics: ``Kubectl.getList`` response for ``pods.metrics.k8s.io``.

        Returns:
            Mapping ``(namespace, pod name) -> (cpu cores, memory bytes)``;
            either value is ``None`` when no container reported a parseable
            quantity for it.
        """
        usage: dict[tuple[str, str], tuple[float | None, float | None]] = {}
        for record in self._records_from_response(raw_metrics):
            metadata = self._k8s_mapping(record.get("metadata"))
            namespace = str(metadata.get("namespace") or "")
            name = str(metadata.get("name") or "")
            containers = record.get("containers")
            if not namespace or not name or not isinstance(containers, list):
                continue
            cpu: float | None = None
            memory: float | None = None
            for container in containers:
                if not isinstance(container, dict):
                    continue
                container_usage = self._k8s_mapping(container.get("usage"))
                container_cpu = self._parse_k8s_quantity(container_usage.get("cpu"))
                container_memory = self._parse_k8s_quantity(container_usage.get("memory"))
                if container_cpu is not None:
                    cpu = (cpu or 0.0) + container_cpu
                if container_memory is not None:
                    memory = (memory or 0.0) + container_memory
            usage[(namespace, name)] = (cpu, memory)
        return usage

    def _k8s_allocatable_millicores(self, raw_nodes: Any) -> float | None:
        """Return the summed allocatable CPU of all Kubernetes nodes.

        Args:
            raw_nodes: Node records (``Kubectl.getList`` for ``nodes``).

        Returns:
            Total ``status.allocatable.cpu`` in millicores, or ``None`` when no
            node reports a positive, parseable value.
        """
        total_cores = 0.0
        for record in self._records_from_response(raw_nodes):
            allocatable = self._k8s_mapping(self._k8s_mapping(record.get("status")).get("allocatable"))
            cores = self._parse_k8s_quantity(allocatable.get("cpu"))
            if cores is not None:
                total_cores += cores
        return total_cores * 1000 if total_cores > 0 else None

    @staticmethod
    def _k8s_workload_state(desired: int, ready: int, updated: int) -> str:
        """Derive the workload state enum value from its replica counters.

        Args:
            desired: Desired replicas (DaemonSet: desired scheduled pods).
            ready: Ready replicas.
            updated: Replicas already on the current pod template.

        Returns:
            ``scaled_down`` (nothing desired), ``unavailable`` (nothing
            ready), ``progressing`` (rollout in progress), ``degraded``
            (fewer ready than desired) or ``running``.
        """
        if desired == 0:
            return "scaled_down"
        if ready == 0:
            return "unavailable"
        if updated < desired:
            return "progressing"
        if ready < desired:
            return "degraded"
        return "running"

    @staticmethod
    def _parse_k8s_quantity(value: Any) -> float | None:
        """Parse a Kubernetes resource quantity into its base unit.

        Handles plain and decimal numbers (``"2"``, ``"0.5"``), SI suffixes
        (``"34111n"``, ``"12u"``, ``"250m"``, ``"1000k"``, ``"1M"``,
        ``"1G"``), binary suffixes (``"54540Ki"``, ``"512Mi"``, ``"1Gi"``,
        ``"1Ti"``) and decimal exponents (``"1e3"``, ``"128974848e0"``).

        Args:
            value: A quantity string as found in Kubernetes objects (numbers
                are accepted as already being in the base unit).

        Returns:
            The value in base units — cores for CPU, bytes for memory — or
            ``None`` for anything that is not a valid, finite, non-negative
            quantity.
        """
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            number = float(value)
        elif isinstance(value, str):
            match = _K8S_QUANTITY_PATTERN.fullmatch(value.strip())
            if match is None:
                return None
            number = float(match.group("number") + (match.group("exponent") or ""))
            number *= _K8S_QUANTITY_SUFFIXES[match.group("suffix") or ""]
        else:
            return None
        if not math.isfinite(number) or number < 0:
            return None
        return number

    def _summarize_k8s(
        self,
        workloads: list[dict[str, Any]],
        services: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Summarize Kubernetes workload and pod counts when k3s is enabled.

        Args:
            workloads: Normalized (and possibly selection-filtered) workloads.
            services: Normalized OMV service records used for the k3s gate.

        Returns:
            ``{}`` when the k3s service is absent or disabled, otherwise
            ``workload_total``, ``workload_running`` (state ``running``),
            ``workload_not_running``, ``pod_total`` and ``pod_running``
            (phase ``Running``); terminating pods are not counted.
        """
        if not self._has_k8s_service(services):
            return {}
        workload_total = 0
        workload_running = 0
        pod_total = 0
        pod_running = 0
        for workload in workloads:
            if not isinstance(workload, dict):
                continue
            workload_total += 1
            if workload.get("state") == "running":
                workload_running += 1
            for pod in workload.get("pods") or []:
                if not isinstance(pod, dict) or pod.get("terminating"):
                    continue
                pod_total += 1
                if pod.get("phase") == "Running":
                    pod_running += 1
        return {
            "workload_total": workload_total,
            "workload_running": workload_running,
            "workload_not_running": workload_total - workload_running,
            "pod_total": pod_total,
            "pod_running": pod_running,
        }

    def _k8s_count(self, value: Any, default: int = 0) -> int:
        """Coerce a Kubernetes integer field (replicas, restarts, seconds).

        Args:
            value: Raw field value.
            default: Returned when the field is absent (``None``/``""``).

        Returns:
            A non-negative int.
        """
        if value in (None, ""):
            return default
        return max(0, int(self._coerce_float(value)))

    @staticmethod
    def _k8s_mapping(value: Any) -> dict[str, Any]:
        """Return ``value`` when it is a dict, else an empty dict (defensive nested access).

        Args:
            value: Any raw payload value.

        Returns:
            The dict itself or ``{}``.
        """
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _is_valid_k8s_name(value: Any) -> bool:
        """Return whether a value is a valid DNS-1123 Kubernetes object name.

        Args:
            value: Candidate namespace or pod name.

        Returns:
            True for a lower-case DNS-1123 subdomain of at most 253 chars.
        """
        return (
            isinstance(value, str)
            and 0 < len(value) <= _K8S_NAME_MAX_LENGTH
            and _K8S_NAME_PATTERN.fullmatch(value) is not None
        )

    @staticmethod
    def _is_timeout_error(err: BaseException) -> bool:
        """Return whether an OMV client error was caused by a client-side timeout.

        ``OMVAPI`` wraps aiohttp/asyncio timeouts into ``OMVConnectionError``
        (twice when ``async_call`` gives up), so the exception chain is walked.

        Args:
            err: The exception raised by ``OMVAPI.async_call``.

        Returns:
            True when a ``TimeoutError`` is anywhere in the cause chain.
        """
        current: BaseException | None = err
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            if isinstance(current, TimeoutError):
                return True
            seen.add(id(current))
            current = current.__cause__ or current.__context__
        return False

    def _normalize_compose(self, response: Any) -> list[dict[str, Any]]:
        """Normalize Docker/Compose containers and extract project relationships."""
        containers: list[dict[str, Any]] = []
        for record in self._records_from_response(response):
            name = self._extract_container_name(record)
            if not name:
                continue

            container_id = self._extract_container_id(record)
            # Docker assigns a new container_id on every recreate (image pull + down/up),
            # while the compose-assigned name stays constant. Keying on name keeps the
            # HA entity/selection identity stable across image updates (Issue #71).
            container_key = name or container_id
            project_name = self._extract_compose_project(record)
            service_name = self._extract_compose_service(record)

            container = {
                **record,
                "container_key": container_key,
                "container_id": container_id,
                "name": name,
                "image": self._extract_container_image(record),
                "version": self._extract_container_version(record),
                "state": self._extract_text_value(record, "state", "State"),
                "status_detail": self._extract_text_value(record, "status", "Status"),
                "created_at": self._coerce_datetime(
                    self._first_present_value(
                        record,
                        "created_at",
                        "createdAt",
                        "CreatedAt",
                        "created",
                        "Created",
                    )
                ),
                "started_at": self._coerce_datetime(
                    self._first_present_value(
                        record,
                        "started_at",
                        "startedAt",
                        "StartedAt",
                        "started",
                        "Started",
                    )
                ),
                "project_key": project_name,
                "project_name": project_name,
                "compose_service": service_name,
                "running": self._coerce_bool(record.get("running")) or self._is_container_running(record),
            }
            container["status"] = self._derive_container_project_status(container)
            containers.append(container)

        return containers

    def _compose_inspect_targets(
        self,
        compose: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return the container subset that should receive inspect lookups."""
        selected_projects = self._selected_values(
            self.config_entry.options,
            CONF_SELECTED_COMPOSE_PROJECTS,
        )
        selected_containers = self._selected_values(
            self.config_entry.options,
            CONF_SELECTED_CONTAINERS,
        )

        targets = compose
        if selected_containers is not None:
            targets = [
                container
                for container in targets
                if str(container.get("container_key") or container.get("name") or "") in selected_containers
            ]
        if selected_projects is not None:
            targets = [
                container
                for container in targets
                if not str(container.get("project_key") or "")
                or str(container.get("project_key") or "") in selected_projects
            ]
        return targets

    async def _fetch_compose_inspect(
        self,
        compose: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Fetch docker inspect payloads for compose containers when available."""
        inspect_by_key: dict[str, dict[str, Any]] = {}
        for container in compose:
            if not isinstance(container, dict):
                continue
            container_id = str(
                container.get("container_id") or container.get("container_key") or container.get("name") or ""
            )
            container_key = str(container.get("container_key") or container.get("name") or "")
            if not container_id or not container_key:
                continue

            response = await self._fetch_optional_background_json(
                "Compose",
                "doContainerCommand",
                {"id": container_id, "command": "inspect", "command2": ""},
            )
            inspect = self._normalize_compose_inspect_response(response)
            if inspect:
                inspect_by_key[container_key] = inspect

        return inspect_by_key

    def _normalize_compose_inspect_response(self, response: Any) -> dict[str, Any] | None:
        """Return the first docker inspect record from a parsed OMV response."""
        if isinstance(response, list):
            first = next((item for item in response if isinstance(item, dict)), None)
            return first

        records = self._records_from_response(response)
        if records:
            return records[0]

        if isinstance(response, dict):
            return response

        return None

    def _merge_compose_inspect(
        self,
        compose: list[dict[str, Any]],
        inspect_by_key: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge inspect metadata into normalized compose containers."""
        merged: list[dict[str, Any]] = []
        for container in compose:
            if not isinstance(container, dict):
                continue
            container_key = str(container.get("container_key") or container.get("name") or "")
            inspect = inspect_by_key.get(container_key)
            if inspect is None:
                merged.append(container)
                continue

            merged_container = {**container, **inspect}
            merged_container["project_key"] = str(container.get("project_key") or "") or self._extract_compose_project(
                merged_container
            )
            merged_container["project_name"] = str(container.get("project_name") or "") or str(
                merged_container.get("project_key") or ""
            )
            merged_container["compose_service"] = str(
                container.get("compose_service") or ""
            ) or self._extract_compose_service(merged_container)
            merged_container["version"] = self._extract_container_version(merged_container)
            merged_container["status"] = self._derive_container_project_status(merged_container)
            merged.append(merged_container)

        return merged

    def _normalize_compose_projects(
        self,
        response: Any,
        compose: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Normalize compose file/project records and merge runtime container counts."""
        compose_counts = self._compose_project_counts(compose)
        projects: dict[str, dict[str, Any]] = {}

        for record in self._records_from_response(response):
            project_name = self._extract_text_value(record, "name", "Name")
            if not project_name:
                continue

            projects[project_name] = {
                **record,
                "project_key": project_name,
                "name": project_name,
                "uuid": self._extract_text_value(record, "uuid", "UUID"),
                "status": self._extract_text_value(record, "status", "Status"),
                "uptime": self._extract_text_value(record, "uptime", "Uptime"),
                "service_name": self._extract_text_value(
                    record,
                    "svcname",
                    "service",
                    "service_name",
                    "serviceName",
                ),
                "image": self._extract_text_value(record, "image", "imgname", "Image"),
                "description": self._extract_text_value(
                    record,
                    "description",
                    "Description",
                ),
                "ports": self._extract_text_value(record, "ports", "Ports"),
                "container_total": 0,
                "container_running": 0,
                "container_not_running": 0,
            }

        for project_name, counts in compose_counts.items():
            project = projects.setdefault(
                project_name,
                {
                    "project_key": project_name,
                    "name": project_name,
                    "uuid": "",
                    "status": "",
                    "uptime": "",
                    "service_name": "",
                    "image": "",
                    "description": "",
                    "ports": "",
                    "container_total": 0,
                    "container_running": 0,
                    "container_not_running": 0,
                },
            )
            project.update(counts)

        return [projects[project_name] for project_name in sorted(projects, key=str.casefold)]

    def _link_compose_projects(
        self,
        compose: list[dict[str, Any]],
        compose_projects: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Attach normalized compose project metadata to container records."""
        project_by_key = {
            str(project.get("project_key") or ""): project
            for project in compose_projects
            if isinstance(project, dict) and str(project.get("project_key") or "")
        }
        linked: list[dict[str, Any]] = []

        for container in compose:
            project_key = str(container.get("project_key") or "")
            project = project_by_key.get(project_key)
            if project is None:
                project = self._match_compose_project(container, compose_projects)
                if project is not None:
                    project_key = str(project.get("project_key") or "")

            if project is None:
                linked.append(container)
                continue

            project_status = self._extract_text_value(project, "status")
            project_name = str(project.get("name") or project_key)
            linked.append(
                {
                    **container,
                    "project_key": project_key,
                    "project_name": project_name,
                    "project_uuid": self._extract_text_value(project, "uuid"),
                    "project_status": project_status or self._derive_container_project_status(container),
                    "project_uptime": self._extract_text_value(project, "uptime"),
                }
            )

        return linked

    def _normalize_compose_volumes(
        self,
        response: Any,
        compose: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Normalize compose volumes from the native OMV endpoint with mount fallback."""
        fallback_volumes = self._normalize_compose_mount_volumes(compose)
        fallback_by_key = {
            str(volume.get("volume_key") or ""): volume
            for volume in fallback_volumes
            if isinstance(volume, dict) and str(volume.get("volume_key") or "")
        }

        native_records = self._records_from_response(response)
        if not native_records:
            return fallback_volumes

        containers_by_volume = self._compose_containers_by_volume(compose)
        volumes: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for record in native_records:
            volume_name = self._extract_text_value(record, "name", "Name")
            if not volume_name:
                continue

            container = containers_by_volume.get(volume_name, {})
            merged = self._build_compose_volume_record(volume_name, record, container)
            if not merged:
                continue

            fallback = fallback_by_key.get(str(merged.get("volume_key") or ""))
            if fallback is not None:
                merged = self._merge_compose_volume_record(merged, fallback)

            seen_keys.add(str(merged.get("volume_key") or ""))
            volumes.append(merged)

        for fallback in fallback_volumes:
            volume_key = str(fallback.get("volume_key") or "")
            if volume_key and volume_key not in seen_keys:
                volumes.append(fallback)

        return volumes

    def _normalize_compose_mount_volumes(
        self,
        compose: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Normalize container mount data into fallback volume records."""
        volumes: list[dict[str, Any]] = []

        for container in compose:
            if not isinstance(container, dict):
                continue

            raw_mounts = self._first_present_value(container, "mounts", "Mounts")
            mounts = self._iter_container_mounts(raw_mounts)
            if not mounts:
                continue

            for index, mount in enumerate(mounts, start=1):
                if isinstance(mount, dict):
                    mount_type = self._extract_text_value(mount, "Type", "type").lower()
                    if mount_type and mount_type != "volume":
                        continue
                    volume_name = self._extract_volume_name(mount, index)
                    volume = self._build_compose_volume_record(volume_name, mount, container)
                elif isinstance(mount, str):
                    # OMV7: plain named-volume string — no size data available
                    volume_name = self._extract_volume_name(mount, index)
                    if not volume_name:
                        continue
                    volume = self._build_compose_volume_record(volume_name, {}, container)
                else:
                    continue
                if volume:
                    volumes.append(volume)

        return volumes

    def _compose_containers_by_volume(
        self,
        compose: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Map volume names to the container that mounts them."""
        containers_by_volume: dict[str, dict[str, Any]] = {}
        for container in compose:
            if not isinstance(container, dict):
                continue
            mounts = self._iter_container_mounts(
                self._first_present_value(container, "Mounts", "mounts"),
            )
            for index, mount in enumerate(mounts, start=1):
                if isinstance(mount, dict):
                    mount_type = self._extract_text_value(mount, "Type", "type").lower()
                    if mount_type and mount_type != "volume":
                        continue
                elif not isinstance(mount, str):
                    continue
                volume_name = self._extract_volume_name(mount, index)
                if volume_name:
                    containers_by_volume.setdefault(volume_name, container)
        return containers_by_volume

    def _build_compose_volume_record(
        self,
        volume_name: str,
        record: dict[str, Any],
        container: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Build one normalized compose volume record."""
        container_key = str(container.get("container_key") or container.get("name") or "")
        if not container_key:
            return None

        return {
            "volume_key": f"{container_key}:{volume_name}",
            "display_name": volume_name,
            "name": volume_name,
            "size_gb": self._extract_volume_size_gb(record),
            "source": self._extract_volume_source(record),
            "destination": self._extract_volume_destination(record),
            "mountpoint": self._extract_text_value(record, "mountpoint", "Mountpoint"),
            "driver": self._extract_text_value(record, "driver", "Driver"),
            "container_key": container_key,
            "container_name": str(container.get("name") or container_key),
            "project_key": str(container.get("project_key") or ""),
            "project_name": str(container.get("project_name") or ""),
            "image": str(container.get("image") or ""),
            "version": str(container.get("version") or ""),
        }

    def _merge_compose_volume_record(
        self,
        primary: dict[str, Any],
        fallback: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge a native OMV volume record with fallback mount metadata."""
        merged = dict(fallback)
        for key, value in primary.items():
            if value not in (None, ""):
                merged[key] = value
        return merged

    def _summarize_compose_projects(
        self,
        compose: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Build Compose project summaries from normalized container data."""
        projects = self._compose_project_counts(compose)
        return [
            {
                "project_key": project_key,
                "name": project_key,
                **counts,
            }
            for project_key, counts in sorted(projects.items(), key=lambda item: item[0].casefold())
        ]

    def _compose_project_counts(
        self,
        compose: list[dict[str, Any]],
    ) -> dict[str, dict[str, int]]:
        """Return per-project container counts from normalized containers."""
        counts: dict[str, dict[str, int]] = {}
        for container in compose:
            if not isinstance(container, dict):
                continue
            project_key = str(container.get("project_key") or "")
            if not project_key:
                continue
            project_counts = counts.setdefault(
                project_key,
                {
                    "container_total": 0,
                    "container_running": 0,
                    "container_not_running": 0,
                },
            )
            project_counts["container_total"] += 1
            if self._is_container_running(container):
                project_counts["container_running"] += 1

        for project_counts in counts.values():
            project_counts["container_not_running"] = max(
                0,
                project_counts["container_total"] - project_counts["container_running"],
            )

        return counts

    def _summarize_compose(
        self,
        compose: list[dict[str, Any]],
        services: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Summarize Docker/Compose container counts when the service is available."""
        if not self._has_container_service(services):
            return {}

        total = 0
        running = 0
        for container in compose:
            if not isinstance(container, dict):
                continue
            total += 1
            if self._is_container_running(container):
                running += 1

        return {
            "total": total,
            "running": running,
            "not_running": max(0, total - running),
        }

    def _derive_container_project_status(self, container: dict[str, Any]) -> str:
        """Return a stable status value for a container or its parent compose file."""
        state = str(container.get("state") or "").strip().lower()
        if state in _CONTAINER_STATE_TO_PROJECT_STATUS:
            return _CONTAINER_STATE_TO_PROJECT_STATUS[state]

        status_detail = str(container.get("status_detail") or "").strip().lower()
        if status_detail.startswith("up"):
            return "UP"
        if status_detail.startswith("exited") or status_detail.startswith("stopped"):
            return "STOPPED"
        if status_detail.startswith("created") or status_detail.startswith("dead"):
            return "DOWN"
        return str(container.get("status") or "")

    def _match_compose_project(
        self,
        container: dict[str, Any],
        compose_projects: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Infer a compose project for OMV payloads that omit project labels."""
        container_name = str(container.get("name") or "")
        compose_service = str(container.get("compose_service") or "")

        for project in compose_projects:
            project_name = str(project.get("project_key") or project.get("name") or "")
            if not project_name:
                continue

            prefixes = [f"{project_name}-", f"{project_name}_"]
            if compose_service:
                prefixes.extend(
                    [
                        f"{project_name}-{compose_service}-",
                        f"{project_name}_{compose_service}_",
                    ]
                )

            if container_name == project_name or any(container_name.startswith(prefix) for prefix in prefixes):
                return project

        return None

    def _extract_container_name(self, record: dict[str, Any]) -> str:
        """Return the most useful container name from a compose payload."""
        value = self._first_present_value(record, "name", "Name", "Names")
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str):
            value = value.split(",", 1)[0].strip().lstrip("/")
            return value
        return ""

    def _extract_container_id(self, record: dict[str, Any]) -> str:
        """Return the runtime container id when the payload provides one.

        Note: this id is reassigned by Docker whenever the container is
        recreated (e.g. image pull + compose down/up), so it must not be
        used as the stable identity key — see ``container_key`` in
        ``_normalize_compose``.
        """
        return self._extract_text_value(
            record,
            "container_id",
            "containerId",
            "id",
            "Id",
            "ID",
        )

    def _extract_container_image(self, record: dict[str, Any]) -> str:
        """Return the normalized image reference for a container."""
        return self._extract_text_value(
            record,
            "image",
            "Image",
            "image_name",
        ) or self._extract_text_value(
            self._nested_record_value(record, "Config") or {},
            "Image",
            "image",
        )

    def _extract_container_version(self, record: dict[str, Any]) -> str:
        """Return the best available version for one container image."""
        metadata_version = self._extract_metadata_value(
            record,
            "org.opencontainers.image.version",
        )
        if metadata_version:
            return metadata_version

        return self._extract_container_image_tag(record)

    def _extract_container_image_tag(self, record: dict[str, Any]) -> str:
        """Return the image tag as a fallback version hint."""
        image = self._extract_container_image(record)
        if not image:
            return ""

        image_without_digest = image.split("@", 1)[0]
        last_segment = image_without_digest.rsplit("/", 1)[-1]
        if ":" not in last_segment:
            return ""

        return last_segment.rsplit(":", 1)[-1].strip()

    def _extract_compose_project(self, record: dict[str, Any]) -> str:
        """Return the compose project name if OMV exposes one explicitly."""
        project = self._extract_text_value(
            record,
            "project",
            "project_name",
            "projectName",
            "compose_project",
            "composeProject",
        )
        if project:
            return project

        labels = record.get("labels") or record.get("Labels")
        if isinstance(labels, dict):
            return str(labels.get("com.docker.compose.project") or "").strip()
        if isinstance(labels, list):
            for label in labels:
                if not isinstance(label, str):
                    continue
                if label.startswith("com.docker.compose.project="):
                    return label.split("=", 1)[1].strip()
        return ""

    def _extract_compose_service(self, record: dict[str, Any]) -> str:
        """Return the compose service name if OMV exposes one explicitly."""
        service = self._extract_text_value(
            record,
            "service",
            "service_name",
            "serviceName",
            "compose_service",
            "composeService",
        )
        if service:
            return service

        labels = record.get("labels") or record.get("Labels")
        if isinstance(labels, dict):
            return str(labels.get("com.docker.compose.service") or "").strip()
        if isinstance(labels, list):
            for label in labels:
                if not isinstance(label, str):
                    continue
                if label.startswith("com.docker.compose.service="):
                    return label.split("=", 1)[1].strip()
        return ""

    def _first_present_value(self, record: dict[str, Any], *keys: str) -> Any:
        """Return the first present record value for a list of possible keys."""
        for key in keys:
            if key in record and record[key] not in (None, ""):
                return record[key]
        return None

    def _extract_text_value(self, record: dict[str, Any], *keys: str) -> str:
        """Return the first non-empty textual value for a list of keys."""
        value = self._first_present_value(record, *keys)
        if value in (None, ""):
            return ""
        return str(value).strip()

    def _extract_metadata_value(self, record: dict[str, Any], metadata_key: str) -> str:
        """Return one metadata value from labels or annotations."""
        candidates = (
            ("labels",),
            ("Labels",),
            ("annotations",),
            ("Annotations",),
            ("config", "labels"),
            ("config", "Labels"),
            ("config", "annotations"),
            ("config", "Annotations"),
            ("Config", "labels"),
            ("Config", "Labels"),
            ("Config", "annotations"),
            ("Config", "Annotations"),
            # docker inspect ImageManifestDescriptor.annotations (nginx, official images)
            ("ImageManifestDescriptor", "annotations"),
            ("imageManifestDescriptor", "annotations"),
            ("imageManifestDescriptor", "Annotations"),
        )
        for path in candidates:
            extracted = self._extract_kv_collection_value(
                self._nested_record_value(record, *path),
                metadata_key,
            )
            if extracted:
                return extracted
        return ""

    def _nested_record_value(self, record: dict[str, Any], *path: str) -> Any:
        """Return a nested value from a record when every path segment is present."""
        value: Any = record
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return None
            value = value[key]
        return value

    def _extract_kv_collection_value(self, value: Any, key: str) -> str:
        """Return a key from dict/list based metadata collections."""
        if isinstance(value, dict):
            extracted = value.get(key)
            return str(extracted).strip() if extracted not in (None, "") else ""

        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    extracted = item.get(key)
                    if extracted not in (None, ""):
                        return str(extracted).strip()
                elif isinstance(item, str) and item.startswith(f"{key}="):
                    return item.split("=", 1)[1].strip()

        if isinstance(value, str) and value.startswith(f"{key}="):
            return value.split("=", 1)[1].strip()

        return ""

    def _iter_container_mounts(self, mounts: Any) -> list[Any]:
        """Return normalized mount items from OMV compose payloads."""
        if isinstance(mounts, list):
            return [item for item in mounts if item not in (None, "")]

        if isinstance(mounts, dict):
            return [mounts]

        if isinstance(mounts, str):
            normalized = mounts.replace("<br/>", "\n")
            return [part.strip() for part in re.split(r"[,\n]", normalized) if part.strip()]

        return []

    def _extract_volume_name(self, mount: Any, index: int) -> str:
        """Return a human readable volume name for one mount record."""
        if isinstance(mount, dict):
            for key in ("name", "Name", "source", "Source"):
                value = mount.get(key)
                if value not in (None, ""):
                    text = str(value).strip()
                    if text:
                        return PurePosixPath(text).name or text
            return f"volume_{index}"

        if isinstance(mount, str):
            text = mount.strip()
            # Absolute paths are bind mounts, not named volumes — skip them
            if text and not text.startswith("/"):
                return PurePosixPath(text).name or text

        return ""

    def _extract_volume_source(self, mount: Any) -> str:
        """Return the volume source value when available."""
        if isinstance(mount, dict):
            return self._extract_text_value(
                mount,
                "source",
                "Source",
                "name",
                "Name",
                "mountpoint",
                "Mountpoint",
            )
        if isinstance(mount, str):
            return mount.strip()
        return ""

    def _extract_volume_destination(self, mount: Any) -> str:
        """Return the mount destination when available."""
        if isinstance(mount, dict):
            return self._extract_text_value(
                mount,
                "destination",
                "Destination",
                "target",
                "Target",
            )
        return ""

    def _extract_volume_size_gb(self, mount: Any) -> float | None:
        """Return the mount size in decimal gigabytes when available."""
        if not isinstance(mount, dict):
            return None

        for key in ("size_gb", "sizeGb", "SizeGb"):
            value = mount.get(key)
            if value not in (None, ""):
                return round(self._coerce_float(value), 1)

        for key in (
            "size",
            "Size",
            "usage",
            "Usage",
            "SizeRw",
            "size_rw",
            "Data",
            "data",
        ):
            value = mount.get(key)
            if value not in (None, ""):
                raw = self._coerce_float(value)
                if raw <= 0:
                    return None
                # Raw integer/float byte counts: compute with enough precision
                # to avoid rounding tiny volumes (< 50 MB) to 0.0 GB.
                if isinstance(value, int | float):
                    return round(raw / 1_000_000_000, 4)
                size_gb = self._coerce_storage_gb(value)
                return size_gb if size_gb > 0 else None

        return None

    def _has_container_service(self, services: list[dict[str, Any]]) -> bool:
        """Return whether Docker/Compose is present as a service."""
        for service in services:
            if not isinstance(service, dict):
                continue
            name = str(service.get("name") or "").strip().lower()
            title = str(service.get("title") or "").strip().lower()
            if name in {"compose", "docker"} or "docker" in title or "compose" in title:
                return True
        return False

    def _has_k8s_service(self, services: list[dict[str, Any]]) -> bool:
        """Return whether the Kubernetes (k3s) service exists and is enabled.

        The openmediavault-k8s plugin registers ``k3s`` in
        ``Services.getStatus``; Kubectl RPCs are only issued when it is
        enabled.

        Args:
            services: Normalized OMV service records.

        Returns:
            True when a service named ``k3s`` is present and enabled.
        """
        for service in services:
            if not isinstance(service, dict):
                continue
            if str(service.get("name") or "").strip().lower() == _K8S_SERVICE_NAME:
                return self._coerce_bool(service.get("enabled"))
        return False

    def _is_container_running(self, container: dict[str, Any]) -> bool:
        """Return whether a compose container is currently running."""
        if container.get("running") is True:
            return True

        state = str(container.get("state") or "").strip().lower()
        if state in {"running", "healthy"}:
            return True
        if state.startswith("running "):
            return True

        status = str(container.get("status_detail") or container.get("status") or "").strip().lower()
        if status in {"running", "up", "healthy"}:
            return True
        return status.startswith("up ") or status.startswith("running ")

    def _apply_storage_metrics(
        self,
        disks: list[dict[str, Any]],
        filesystems: list[dict[str, Any]],
    ) -> None:
        """Project filesystem metrics onto each disk-like device.

        ZFS pool metrics are intentionally NOT projected onto a member disk:
        a pool spans a set of member disks and now has its own logical device
        (Issue #113), so its storage metrics live on that pool device instead
        of being merged into one member's physical-disk device.
        """
        best_by_disk: dict[str, dict[str, Any]] = {}

        for filesystem in filesystems:
            # ZFS filesystems belong to pool/dataset devices (Issue #113),
            # not to a member disk — skip them so their metrics and labels
            # are not projected onto the first member disk.
            if filesystem.get("type") == "zfs":
                continue
            disk_key = str(filesystem.get("disk_key") or "")
            if not disk_key:
                continue
            candidate = {
                "storage_source": "filesystem",
                "storage_label": filesystem.get("label") or filesystem.get("mountdir") or filesystem.get("uuid"),
                "total_size_gb": filesystem.get("size"),
                "used_size_gb": filesystem.get("used"),
                "free_size_gb": filesystem.get("available"),
                "used_percentage": filesystem.get("percentage"),
                "free_percentage": filesystem.get("free_percentage"),
            }
            self._set_best_storage_candidate(best_by_disk, disk_key, candidate)

        for disk in disks:
            disk_key = str(disk.get("disk_key") or "")
            stored_candidate = best_by_disk.get(disk_key)
            if stored_candidate is None:
                continue
            disk.update(stored_candidate)

    def _set_best_storage_candidate(
        self,
        best_by_disk: dict[str, dict[str, Any]],
        disk_key: str,
        candidate: dict[str, Any],
        *,
        prefer: bool = False,
    ) -> None:
        """Keep the most useful storage candidate for a disk."""
        current = best_by_disk.get(disk_key)
        if current is None:
            best_by_disk[disk_key] = candidate
            return
        candidate_size = self._coerce_float(candidate.get("total_size_gb"))
        current_size = self._coerce_float(current.get("total_size_gb"))
        if prefer or candidate_size > current_size:
            best_by_disk[disk_key] = candidate

    def _map_zfs_pool_to_disk(
        self,
        mountpoint: str,
        name: str,
        filesystems: list[dict[str, Any]],
        disks: list[dict[str, Any]],
        record: dict[str, Any],
    ) -> str | None:
        """Map a ZFS pool to the same owner as its mounted filesystem."""
        normalized_mountpoint = mountpoint.rstrip("/") if mountpoint else ""
        mountpoint_name = PurePosixPath(normalized_mountpoint).name if normalized_mountpoint else ""
        for filesystem in filesystems:
            if not isinstance(filesystem, dict):
                continue
            filesystem_mountdir = str(filesystem.get("mountdir") or "")
            normalized_filesystem_mountdir = filesystem_mountdir.rstrip("/")
            filesystem_mount_name = (
                PurePosixPath(normalized_filesystem_mountdir).name if normalized_filesystem_mountdir else ""
            )

            if (
                normalized_mountpoint
                and normalized_filesystem_mountdir
                and (
                    normalized_filesystem_mountdir == normalized_mountpoint
                    or normalized_filesystem_mountdir.startswith(f"{normalized_mountpoint}/")
                    or normalized_mountpoint.startswith(f"{normalized_filesystem_mountdir}/")
                )
            ):
                return str(filesystem.get("disk_key") or "") or None
            if name and str(filesystem.get("label") or "") == name:
                return str(filesystem.get("disk_key") or "") or None
            if name and filesystem_mount_name == name:
                return str(filesystem.get("disk_key") or "") or None
            if mountpoint_name and filesystem_mount_name == mountpoint_name:
                return str(filesystem.get("disk_key") or "") or None

        for field in ("id", "origin"):
            normalized = self._normalize_device_reference(record.get(field))
            if not normalized:
                continue
            for disk in disks:
                if normalized in self._disk_record_keys(disk):
                    return str(disk.get("disk_key") or disk.get("devicename") or "")

        return self._match_disk_by_size(record.get("size"), disks)

    _VIRTUAL_FS_TYPE_PREFIXES = ("fuse.",)
    _VIRTUAL_FS_TYPES = frozenset(
        {
            "mergerfs",
            "nfs",
            "nfs4",
            "cifs",
            "smbfs",
            "sshfs",
            "9p",
            "virtiofs",
            "overlay",
        }
    )

    def _map_filesystem_to_disk(
        self,
        filesystem: dict[str, Any],
        disks: list[dict[str, Any]],
    ) -> str | None:
        """Map a filesystem to its parent disk using the available device paths."""
        candidates = {
            self._normalize_device_reference(filesystem.get("devicename")),
            self._normalize_device_reference(filesystem.get("devicefile")),
            self._normalize_device_reference(filesystem.get("canonicaldevicefile")),
            self._normalize_device_reference(filesystem.get("parentdevicefile")),
        }
        candidates.discard("")

        for disk in disks:
            disk_keys = self._disk_record_keys(disk)
            if candidates & disk_keys:
                return str(disk.get("disk_key") or disk.get("devicename") or "")

        for candidate in list(candidates):
            parent_candidate = re.sub(r"p?\d+$", "", candidate)
            if parent_candidate == candidate:
                continue
            for disk in disks:
                if parent_candidate in self._disk_record_keys(disk):
                    return str(disk.get("disk_key") or disk.get("devicename") or "")

        if self._is_virtual_filesystem_type(str(filesystem.get("type") or "")):
            return None

        return self._match_disk_by_size(filesystem.get("size"), disks)

    def _is_virtual_filesystem_type(self, fs_type: str) -> bool:
        """Return whether a filesystem type is virtual or network-backed."""
        lowered = fs_type.lower()
        if lowered in self._VIRTUAL_FS_TYPES:
            return True
        return any(lowered.startswith(prefix) for prefix in self._VIRTUAL_FS_TYPE_PREFIXES)

    def _match_disk_by_size(
        self,
        observed_size_gb: Any,
        disks: list[dict[str, Any]],
    ) -> str | None:
        """Match a storage item to a unique disk by approximate size."""
        size_gb = self._coerce_float(observed_size_gb)
        if size_gb <= 0:
            return None

        exact_candidates = {
            str(disk.get("disk_key") or disk.get("devicename") or "")
            for disk in disks
            if abs(self._coerce_float(disk.get("total_size_gb")) - size_gb) <= 1.0
        }
        exact_candidates.discard("")
        if len(exact_candidates) == 1:
            return next(iter(exact_candidates))

        approximate_candidates = {
            str(disk.get("disk_key") or disk.get("devicename") or "")
            for disk in disks
            if self._coerce_float(disk.get("total_size_gb")) >= size_gb
            and self._coerce_float(disk.get("total_size_gb")) > 0
            and (self._coerce_float(disk.get("total_size_gb")) - size_gb)
            / self._coerce_float(disk.get("total_size_gb"))
            <= 0.08
        }
        approximate_candidates.discard("")
        if len(approximate_candidates) == 1:
            return next(iter(approximate_candidates))

        return None

    def _selected_values(
        self,
        options: Mapping[str, Any],
        key: str,
        *,
        empty_means_all: bool = False,
    ) -> set[str] | None:
        """Return selected values, or None when the option should not filter.

        Args:
            options: Persisted config-entry options.
            key: Selection field to read.
            empty_means_all: Treat an explicit empty list as no filter.
        """
        if key not in options:
            return None
        values = {str(value) for value in options.get(key, [])}
        if empty_means_all and not values:
            return None
        return values

    def _filter_collection(
        self,
        collection: Any,
        selected: set[str] | None,
        key_fn: Callable[[dict[str, Any]], str],
    ) -> list[dict[str, Any]]:
        """Filter a normalized collection using its selection set."""
        items = [item for item in collection if isinstance(item, dict)] if isinstance(collection, list) else []
        if selected is None:
            return items
        return [item for item in items if key_fn(item) in selected]

    def _disk_record_keys(self, record: dict[str, Any]) -> set[str]:
        """Return all lookup keys that can identify a disk record."""
        keys = {
            self._normalize_device_reference(record.get("disk_key")),
            self._normalize_device_reference(record.get("devicename")),
            self._normalize_device_reference(record.get("devicefile")),
            self._normalize_device_reference(record.get("canonicaldevicefile")),
        }
        keys.discard("")
        return keys

    def _normalize_device_reference(self, value: Any) -> str:
        """Normalize device references for matching between disks and filesystems."""
        if value in (None, ""):
            return ""
        text = str(value).strip()
        if text.startswith("/dev/"):
            text = text[5:]
        if text.startswith("mapper/"):
            text = text[len("mapper/") :]
        return text

    def _extract_raid_level(self, description: str) -> str:
        """Extract a RAID level hint from the disk description."""
        match = re.search(r"raid\s*([0-9]+)", description, re.IGNORECASE)
        if match:
            return f"raid{match.group(1)}"
        return "unknown"

    def _raid_health_from_disk(self, disk: dict[str, Any]) -> str:
        """Derive a coarse RAID health state from the disk record."""
        status = str(disk.get("overallstatus") or "").upper()
        if status in {"PASSED", "GOOD", "ONLINE"}:
            return "clean"
        if status and status != "UNKNOWN":
            return status.lower()
        if disk.get("israid") or disk.get("is_logical"):
            return "clean"
        return "unknown"

    def _coerce_storage_gb(self, value: Any) -> float:
        """Best-effort conversion of storage values to decimal gigabytes."""
        if value in (None, ""):
            return 0.0
        if isinstance(value, int | float):
            return round(float(value) / 1000000000, 1)
        if isinstance(value, str):
            match = re.search(r"(-?\d+(?:[\.,]\d+)?)\s*([kmgtpezy]?i?b)?", value.strip(), re.IGNORECASE)
            if not match:
                return 0.0
            number = float(match.group(1).replace(",", "."))
            unit = (match.group(2) or "b").lower()
            factors = {
                "b": 1 / 1000000000,
                "kb": 1 / 1000000,
                "mb": 1 / 1000,
                "gb": 1,
                "tb": 1000,
                "pb": 1000000,
                "kib": 1024 / 1000000000,
                "mib": 1048576 / 1000000000,
                "gib": 1073741824 / 1000000000,
                "tib": 1099511627776 / 1000000000,
            }
            return round(number * factors.get(unit, 1), 1)
        return 0.0

    def _format_storage_gb(self, value: float) -> str:
        """Format decimal gigabytes for device metadata."""
        if value <= 0:
            return "unknown"
        return f"{value:.1f} GB"

    def _response_contains_records(self, response: Any) -> bool:
        """Return whether an OMV response already contains record objects."""
        if isinstance(response, list):
            return any(isinstance(item, dict) for item in response)
        if isinstance(response, dict):
            data = response.get("data")
            return isinstance(data, list)
        return False

    def _records_from_response(self, response: Any) -> list[dict[str, Any]]:
        """Extract record lists from OMV responses."""
        if isinstance(response, list):
            return [item for item in response if isinstance(item, dict)]
        if isinstance(response, dict):
            if isinstance(response.get("data"), list):
                return [item for item in response["data"] if isinstance(item, dict)]
            return [response]
        return []

    def _parse_uptime_seconds(self, value: Any) -> int:
        """Convert OMV uptime values into seconds."""
        if isinstance(value, int | float):
            return max(0, int(value))

        if isinstance(value, str):
            stripped = value.strip()
            try:
                return max(0, int(float(stripped)))
            except ValueError:
                match = re.match(
                    r"(?P<days>\d+)\s+days\s+(?P<hours>\d+)\s+hours\s+(?P<minutes>\d+)\s+minutes\s+(?P<seconds>\d+)\s+seconds",
                    stripped,
                )
                if match:
                    return (
                        int(match.group("days")) * 86400
                        + int(match.group("hours")) * 3600
                        + int(match.group("minutes")) * 60
                        + int(match.group("seconds"))
                    )

        return 0

    def _coerce_float(self, value: Any) -> float:
        """Best-effort float conversion for OMV responses."""
        if value in (None, ""):
            return 0.0
        if isinstance(value, bool):
            return float(value)
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, str):
            normalized = value.strip().replace(",", ".")
            match = re.search(r"-?\d+(?:\.\d+)?", normalized)
            if match:
                return float(match.group(0))
        return 0.0

    def _coerce_optional_float(self, value: Any) -> float | None:
        """Convert numeric values while preserving missing values as None."""
        if value in (None, ""):
            return None
        return round(self._coerce_float(value), 1)

    def _coerce_datetime(self, value: Any) -> datetime | None:
        """Best-effort conversion for timestamp-like OMV values."""
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        if isinstance(value, int | float):
            timestamp = float(value)
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, tz=UTC)
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            numeric_match = re.fullmatch(r"-?\d+(?:\.\d+)?", stripped)
            if numeric_match:
                return self._coerce_datetime(float(stripped))
            normalized = stripped.replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                return None
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return None

    def _coerce_bool(self, value: Any) -> bool:
        """Normalize OMV bool-like values."""
        if isinstance(value, bool):
            return value
        if isinstance(value, int | float):
            return bool(value)
        if isinstance(value, str):
            return value.lower() in {"1", "true", "yes", "on", "up"}
        return False
