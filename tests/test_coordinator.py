"""Tests for the OMV data coordinator."""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Coroutine
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aioresponses import aioresponses
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.omv import _async_cleanup_stale_registry_entries
from custom_components.omv.const import (
    CONF_MAX_CONSECUTIVE_FAILURES,
    CONF_SELECTED_COMPOSE_PROJECTS,
    CONF_SELECTED_CONTAINERS,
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
    DOMAIN,
    K8S_WORKLOAD_STATES,
)
from custom_components.omv.coordinator import (
    _K8S_DELETE_TIMEOUT,
    _K8S_NODES_REFRESH_SECONDS,
    OMVDataUpdateCoordinator,
)
from custom_components.omv.exceptions import OMVApiError, OMVConnectionError, OMVTimeoutError
from custom_components.omv.omv_api import OMVAPI


async def _success_async_call(service, method, params=None, **kwargs):
    """Mock a full successful round of OMV RPCs for coordinator update tests."""
    if (service, method) == ("Compose", "getVolumesBg"):
        return {"filename": "compose-volumes.json"}
    if (service, method) == ("Compose", "doContainerCommand"):
        return {"filename": f"inspect-{params['id']}.json"}
    if (service, method) == ("Exec", "getOutput"):
        outputs = {
            "compose-volumes.json": json.dumps(
                {
                    "total": 1,
                    "data": [
                        {
                            "name": "paperless_data",
                            "size": 12300000000,
                            "mountpoint": "/var/lib/docker/volumes/paperless_data/_data",
                            "driver": "local",
                        }
                    ],
                }
            ),
            "inspect-ctr-paperless-app.json": json.dumps(
                [
                    {
                        "Mounts": [
                            {
                                "Type": "volume",
                                "Name": "paperless_data",
                                "Destination": "/usr/src/paperless/data",
                            }
                        ],
                        "Config": {
                            "Labels": {
                                "com.docker.compose.project": "paperless",
                                "com.docker.compose.service": "webserver",
                                "org.opencontainers.image.version": "2.15.3",
                            }
                        },
                    }
                ]
            ),
        }
        return {"running": False, "output": outputs[params["filename"]]}

    responses = {
        ("System", "getInformation"): {
            "hostname": "nas",
            "version": "8.1.2-1",
            "cpuModelName": "Intel(R) N100",
            "kernel": "Linux 6.6.0-omv",
            "cpuUtilization": 25.4,
            "memTotal": 100,
            "memUsed": 50,
            "uptime": 3600,
            "loadAverage": {"1min": 1.0, "5min": 0.5, "15min": 0.25},
            "rebootRequired": True,
            "availablePkgUpdates": 2,
        },
        ("CpuTemp", "get"): {"cputemp": 47.5},
        ("FileSystemMgmt", "enumerateFilesystems"): [
            {
                "uuid": "fs-1",
                "label": "data",
                "type": "ext4",
                "mounted": True,
                "devicefile": "/dev/sda1",
                "canonicaldevicefile": "/dev/sda1",
                "parentdevicefile": "/dev/sda",
                "available": 50 * 1073741824,
                "size": 100 * 1073741824,
                "percentage": 50,
                "mountdir": "/srv/data",
            }
        ],
        ("Services", "getStatus"): [
            {"name": "ssh", "title": "SSH", "running": True, "enabled": True},
            {"name": "compose", "title": "Docker", "running": True, "enabled": True},
        ],
        ("Network", "enumerateDevices"): [
            {
                "uuid": "net-1",
                "devicename": "eth0",
                "type": "ethernet",
                "stats": {"rx_bytes": 1000, "tx_bytes": 500},
            }
        ],
        ("DiskMgmt", "enumerateDevices"): [
            {
                "devicename": "sda",
                "canonicaldevicefile": "/dev/sda",
                "devicefile": "/dev/sda",
                "model": "Disk",
            }
        ],
        ("Smart", "getListBg"): [{"devicename": "sda", "temperature": 32, "overallstatus": "PASSED"}],
        ("Smart", "getAttributes"): [{"attrname": "Raw_Read_Error_Rate", "rawvalue": "0 0 0"}],
        ("compose", "getContainerList"): {
            "data": [
                {
                    "id": "ctr-paperless-app",
                    "name": "paperless-app",
                    "image": "ghcr.io/paperless-ngx/paperless-ngx:latest",
                    "state": "running",
                    "status": "Up 5 minutes",
                    "createdAt": "2026-03-13T10:00:00Z",
                    "startedAt": "2026-03-13T10:05:00Z",
                    "project": "paperless",
                    "service": "webserver",
                }
            ]
        },
        ("compose", "getFileList"): {
            "data": [
                {
                    "uuid": "proj-paperless",
                    "name": "paperless",
                    "status": "UP",
                    "uptime": "Up 5 minutes",
                    "svcname": "webserver",
                    "image": "ghcr.io/paperless-ngx/paperless-ngx:latest",
                }
            ]
        },
        ("Kvm", "getVmList"): {"data": []},
        ("TempMon", "getSensorsList"): {"data": [], "total": 0},
        ("zfs", "listPools"): [{"name": "tank", "state": "ONLINE"}],
        ("Apt", "getUpgradedList"): {
            "total": 1,
            "data": [
                {
                    "name": "docker-ce",
                    "version": "5:29.4.2-1~debian.12~bookworm",
                    "summary": "Docker: the open-source application container engine",
                    "maintainer": "Docker <support@docker.com>",
                    "homepage": "https://www.docker.com",
                    "repository": "Docker CE/bookworm",
                    "installedsize": 22735244,
                }
            ],
        },
        ("Nut", "getStats"): "Service disabled",
        ("Rsync", "getList"): [],
        ("Cron", "getList"): [],
        ("zfs", "listDatasets"): [],
        ("zfs", "getAllSnapshots"): [],
        ("MdMgmt", "enumerateDevices"): [],
    }
    return responses[(service, method)]


@pytest.mark.asyncio
async def test_coordinator_fetches_expected_data(hass, config_entry) -> None:
    """Test the coordinator normalizes the main OMV payloads."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock(side_effect=_success_async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["hwinfo"]["cpuModel"] == "Intel(R) N100"
    assert data["hwinfo"]["kernel"] == "Linux 6.6.0-omv"
    assert data["hwinfo"]["pkgUpdatesAvailable"] is True
    assert data["hwinfo"]["rebootRequired"] is True
    assert data["fs"][0]["disk_key"] == "sda"
    assert data["fs"][0]["free_percentage"] == 50.0
    assert data["disk"][0]["overallstatus"] == "PASSED"
    assert data["disk"][0]["raid_level"] == "unknown"
    assert data["disk"][0]["smart_details"]["temperature"] == 32
    assert data["disk"][0]["smart_attributes"]["Raw_Read_Error_Rate"] == "0"
    assert data["compose"][0]["container_key"] == "paperless-app"
    assert data["compose"][0]["project_key"] == "paperless"
    assert data["compose"][0]["version"] == "2.15.3"
    assert data["compose"][0]["status_detail"] == "Up 5 minutes"
    assert data["compose"][0]["project_status"] == "UP"
    assert data["compose_projects"][0]["container_total"] == 1
    assert data["compose_projects"][0]["uuid"] == "proj-paperless"
    assert data["compose_projects"][0]["status"] == "UP"
    assert data["compose_volumes"][0]["name"] == "paperless_data"
    assert data["compose_volumes"][0]["size_gb"] == 12.3
    assert data["zfs"][0]["name"] == "tank"
    assert any(
        call.args == ("compose", "getContainerList", {"start": 0, "limit": 999})
        for call in api.async_call.await_args_list
    )
    assert any(
        call.args == ("compose", "getFileList", {"start": 0, "limit": 999}) for call in api.async_call.await_args_list
    )
    assert any(
        call.args
        == (
            "Compose",
            "getVolumesBg",
            {"start": 0, "limit": -1, "sortdir": "asc", "sortfield": "name"},
        )
        for call in api.async_call.await_args_list
    )
    assert any(call.args[:2] == ("Compose", "doContainerCommand") for call in api.async_call.await_args_list)


@pytest.mark.asyncio
async def test_update_data_raises_reauth_on_two_factor_challenge(hass, config_entry) -> None:
    """A 2FA challenge surviving the API client's auto-reconnect must trigger reauth.

    Regression test: previously this fell into the "cached data" fallback and
    entities silently froze on stale values forever instead of prompting the
    user to log back in.
    """
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.omv.exceptions import OMVTwoFactorRequiredError

    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock(side_effect=OMVTwoFactorRequiredError("2FA required", challenge_kind="totp"))
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_update_data_serves_cached_data_within_grace_window(coordinator, sample_data) -> None:
    """Failures 1..N (default max_consecutive_failures) still return cached data."""
    coordinator._last_valid_data = sample_data
    coordinator.api.async_call = AsyncMock(side_effect=OMVConnectionError("down"))

    for expected_failures in range(1, DEFAULT_MAX_CONSECUTIVE_FAILURES + 1):
        result = await coordinator._async_update_data()
        assert result["hwinfo"]["hostname"] == "nas"
        assert coordinator._consecutive_failures == expected_failures
        assert coordinator.reachable is False


@pytest.mark.asyncio
async def test_update_data_raises_after_grace_window_exceeded(coordinator, sample_data) -> None:
    """The (N+1)th consecutive failure raises UpdateFailed instead of serving cache."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    coordinator._last_valid_data = sample_data
    coordinator.api.async_call = AsyncMock(side_effect=OMVConnectionError("down"))

    for _ in range(DEFAULT_MAX_CONSECUTIVE_FAILURES):
        await coordinator._async_update_data()

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.reachable is False


@pytest.mark.asyncio
async def test_update_data_success_resets_failure_counter(hass, config_entry, sample_data) -> None:
    """A successful poll resets the failure counter and reachable flag."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock(side_effect=OMVConnectionError("down"))
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})
    coordinator._last_valid_data = sample_data

    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert coordinator._consecutive_failures == 2
    assert coordinator.reachable is False

    api.async_call = AsyncMock(side_effect=_success_async_call)
    data = await coordinator._async_update_data()

    assert coordinator._consecutive_failures == 0
    assert coordinator.reachable is True
    assert data["hwinfo"]["cpuModel"] == "Intel(R) N100"


@pytest.mark.asyncio
async def test_update_data_raises_immediately_with_no_cache(coordinator) -> None:
    """The first-ever failure with no cached data raises immediately, ignoring the threshold."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    coordinator._last_valid_data = {}
    coordinator.api.async_call = AsyncMock(side_effect=OMVConnectionError("down"))

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator._consecutive_failures == 1
    assert coordinator.reachable is False


@pytest.mark.asyncio
async def test_update_data_threshold_reads_from_options(hass, config_entry, sample_data) -> None:
    """The grace window length is read from CONF_MAX_CONSECUTIVE_FAILURES."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_MAX_CONSECUTIVE_FAILURES: 1},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock(side_effect=OMVConnectionError("down"))

    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})
    coordinator._last_valid_data = sample_data

    from homeassistant.helpers.update_coordinator import UpdateFailed

    result = await coordinator._async_update_data()
    assert result["hwinfo"]["hostname"] == "nas"

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_uses_mdmgmt_inventory_for_unmounted_md_arrays(hass, config_entry) -> None:
    """Test OMV 7 MdMgmt data creates md RAID devices even without filesystem entries."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {
                "hostname": "omv7",
                "version": "7.7.24-7",
                "cpuModelName": "Intel(R) Core(TM)",
                "kernel": "Linux 6.1.0-omv",
                "cpuUtilization": 12.5,
                "memTotal": 100,
                "memUsed": 25,
                "uptime": 3600,
                "loadAverage": {"1min": 0.1, "5min": 0.2, "15min": 0.3},
                "rebootRequired": False,
                "availablePkgUpdates": 0,
            },
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("MdMgmt", "enumerateDevices"): [
                {
                    "name": "omv7:0",
                    "devicefile": "/dev/md0",
                    "uuid": "74ab321f:98567b3e:db248598:80f5dd6a",
                    "level": "raid0",
                    "numdevices": 2,
                    "devices": ["/dev/loop10", "/dev/loop11"],
                    "size": "2143289344",
                    "state": "clean",
                    "description": "Software RAID omv7:0 [/dev/md0, raid0, 1.99 GiB]",
                }
            ],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): [],
            ("zfs", "listPools"): [],
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    await coordinator.async_init(await async_call("System", "getInformation"))
    data = await coordinator._async_update_data()

    md_disk = next(disk for disk in data["disk"] if disk["disk_key"] == "md0")
    raid = next(raid for raid in data["raid"] if raid["device"] == "md0")

    assert md_disk["israid"] is True
    assert md_disk["is_logical"] is True
    assert md_disk["raid_level"] == "raid0"
    assert md_disk["devicefile"] == "/dev/md0"
    assert md_disk["raid_member_disks"] == ["loop10", "loop11"]
    assert raid["health"] == "clean"
    assert raid["member_disks"] == ["loop10", "loop11"]


@pytest.mark.asyncio
async def test_coordinator_suppresses_pool_root_dataset(hass, config_entry) -> None:
    """Issue #113: a pool's root dataset (path == pool name) is not a dataset.

    ``zfs.listDatasets`` returns the pool's own root dataset as a
    ``Filesystem`` record whose ``path`` carries no ``/`` (e.g. ``pool1``).
    That record is the pool itself, not a dataset under it, so it must be
    dropped — otherwise a duplicate ``ZFS Dataset pool1`` device appears
    next to the ``ZFS Pool pool1`` device. Real sub-datasets (with a slash)
    are kept.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.30:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {
                "hostname": "omv8",
                "version": "8.5.8-1",
                "cpuModelName": "Intel(R) Core(TM)",
                "kernel": "Linux 6.1.0-omv",
                "cpuUtilization": 12.5,
                "memTotal": 100,
                "memUsed": 25,
            },
            ("CpuTemp", "get"): {},
            ("DiskMgmt", "enumerateDevices"): [
                {"devicename": "sdb", "devicefile": "/dev/sdb", "israid": False, "overallstatus": "PASSED"},
                {"devicename": "sdc", "devicefile": "/dev/sdc", "israid": False, "overallstatus": "PASSED"},
            ],
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): [],
            ("zfs", "listPools"): [
                {
                    "name": "pool1",
                    "state": "ONLINE",
                    "mountpoint": "/pool1",
                    "size": "2000000000000",
                    "alloc": "1000000000000",
                    "free": "1000000000000",
                    "capacity": 50.0,
                },
            ],
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [
                {
                    "name": "pool1",
                    "path": "pool1",
                    "type": "Filesystem",
                    "used": "500000000000",
                    "available": "1500000000000",
                    "mountpoint": "/pool1",
                },
                {
                    "name": "pool1/containers",
                    "path": "pool1/containers",
                    "type": "Filesystem",
                    "used": "420000000000",
                    "available": "579000000000",
                    "mountpoint": "/pool1/containers",
                },
                {
                    "name": "pool1/containers/immich",
                    "path": "pool1/containers/immich",
                    "type": "Filesystem",
                    "used": "120000000000",
                    "available": "579000000000",
                    "mountpoint": "/pool1/containers/immich",
                },
                {"name": "pool1@first", "path": "pool1@first", "type": "Snapshot"},
            ],
            ("zfs", "getAllSnapshots"): [
                {"name": "pool1@first", "path": "pool1@first", "type": "Snapshot"},
            ],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    await coordinator.async_init(await async_call("System", "getInformation"))
    data = await coordinator._async_update_data()

    dataset_paths = [d["path"] for d in data["zfs_datasets"]]
    # The pool's root dataset (path "pool1", no slash) is suppressed.
    assert "pool1" not in dataset_paths
    # Real sub-datasets (with a slash) are kept.
    assert "pool1/containers" in dataset_paths
    assert "pool1/containers/immich" in dataset_paths
    # Pool-level capacity fields survive normalization on the pool record.
    pool = data["zfs"][0]
    assert pool["name"] == "pool1"
    assert pool["size"] is not None
    assert pool["alloc"] is not None


@pytest.mark.asyncio
async def test_coordinator_reports_degraded_md_array_on_omv8(hass, config_entry) -> None:
    """Issue #93: a degraded md array on OMV 8 must not report 'clean'.

    OMV 8's DiskMgmt.enumerateDevices only returns physical disks (no md
    state field), so without MdMgmt a degraded array was forced to 'clean'.
    The coordinator now fetches MdMgmt on OMV 8 too, so md0's mdadm state
    ('clean, degraded') reaches the RAID record.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.20:80"

    async def async_call(service, method, params=None, **kwargs):
        physical_disks = [
            {"devicename": "sda", "devicefile": "/dev/sda", "israid": True, "overallstatus": "PASSED"},
            {"devicename": "sdb", "devicefile": "/dev/sdb", "israid": True, "overallstatus": "PASSED"},
            {"devicename": "sdc", "devicefile": "/dev/sdc", "israid": True, "overallstatus": "PASSED"},
            {"devicename": "sde", "devicefile": "/dev/sde", "israid": True, "overallstatus": "PASSED"},
            {"devicename": "sdf", "devicefile": "/dev/sdf", "israid": True, "overallstatus": "PASSED"},
        ]
        responses = {
            ("System", "getInformation"): {
                "hostname": "omv8",
                "version": "8.5.8-1",
                "cpuModelName": "Intel(R) Core(TM)",
                "kernel": "Linux 6.1.0-omv",
                "cpuUtilization": 12.5,
                "memTotal": 100,
                "memUsed": 25,
                "uptime": 3600,
                "loadAverage": {"1min": 0.1, "5min": 0.2, "15min": 0.3},
                "rebootRequired": False,
                "availablePkgUpdates": 0,
            },
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [
                {
                    "uuid": "fs-md0",
                    "type": "ext4",
                    "devicename": "md0",
                    "devicefile": "/dev/md0",
                    "size": "4883151360",
                    "usedsize": "2000000000",
                    "mountpoint": "/mnt/SaveData",
                }
            ],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            # OMV 8 DiskMgmt returns ONLY physical disks - no md0, no state field.
            ("DiskMgmt", "enumerateDevices"): physical_disks,
            # mdadm --detail reports 'clean, degraded' for the array.
            ("MdMgmt", "enumerateDevices"): [
                {
                    "name": "openmediavault:0",
                    "devicefile": "/dev/md0",
                    "uuid": "8b63270d:21cd14fe:c34a4b49:4a02001a",
                    "level": "raid5",
                    "numdevices": 6,
                    "devices": ["/dev/sdb", "/dev/sdc", "/dev/sde", "/dev/sdf", "/dev/sda"],
                    "size": "4883151360",
                    "state": "clean, degraded",
                    "description": "Software RAID openmediavault:0 [/dev/md0, raid5, 4.55 TiB]",
                }
            ],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): [],
            ("zfs", "listPools"): [],
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    await coordinator.async_init(await async_call("System", "getInformation"))
    data = await coordinator._async_update_data()

    md_disk = next(disk for disk in data["disk"] if disk["disk_key"] == "md0")
    raid = next(raid for raid in data["raid"] if raid["device"] == "md0")

    assert md_disk["israid"] is True
    assert md_disk["is_logical"] is True
    # The degraded mdadm state must reach the disk record, not be lost.
    assert md_disk["overallstatus"] == "clean, degraded"
    # The bug: this used to be hardcoded to 'clean' on OMV 8.
    assert raid["health"] == "clean, degraded"
    assert raid["member_disks"] == ["sdb", "sdc", "sde", "sdf", "sda"]


@pytest.mark.asyncio
async def test_container_version_prefers_metadata_over_image_tag(hass, config_entry) -> None:
    """Test labels, annotations and config labels beat the image tag fallback."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    assert (
        coordinator._extract_container_version(
            {
                "image": "vaultwarden/server:latest",
                "labels": {"org.opencontainers.image.version": "1.33.2"},
            }
        )
        == "1.33.2"
    )
    assert (
        coordinator._extract_container_version(
            {
                "image": "nginx:stable",
                "annotations": {"org.opencontainers.image.version": "1.27.4"},
            }
        )
        == "1.27.4"
    )
    assert (
        coordinator._extract_container_version(
            {
                "image": "custom/app:latest",
                "Config": {"Labels": {"org.opencontainers.image.version": "2026.3.0"}},
            }
        )
        == "2026.3.0"
    )
    # nginx / official images: version lives in ImageManifestDescriptor.annotations
    assert (
        coordinator._extract_container_version(
            {
                "image": "nginx:latest",
                "ImageManifestDescriptor": {
                    "annotations": {
                        "org.opencontainers.image.version": "1.29.6",
                    }
                },
            }
        )
        == "1.29.6"
    )


@pytest.mark.asyncio
async def test_parse_json_text_strips_shell_boilerplate(hass, config_entry) -> None:
    """OMV Exec.getOutput prepends a shell command header before the JSON payload.

    _parse_json_text must skip that header and still return valid parsed data.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    shell_prefix = (
        "export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin; "
        "export LC_ALL=C.UTF-8; export LANGUAGE=; "
        "docker inspect abc123 2>&1\n"
    )
    inspect_payload = [
        {
            "Id": "abc123",
            "Config": {"Labels": {"org.opencontainers.image.version": "1.29.6"}},
            "ImageManifestDescriptor": {"annotations": {"org.opencontainers.image.version": "1.29.6"}},
        }
    ]
    raw = shell_prefix + json.dumps(inspect_payload)
    parsed = coordinator._parse_json_text(raw)
    assert parsed == inspect_payload

    # Also verify that version extraction works end-to-end once parsed
    inspect_data = parsed[0]
    version = coordinator._extract_container_version({"image": "nginx:latest", **inspect_data})
    assert version == "1.29.6"


@pytest.mark.asyncio
async def test_fetch_optional_background_json_with_shell_boilerplate(hass, config_entry) -> None:
    """Background inspect output with shell header still yields correct version.

    This is the exact pattern OMV7 returns for doContainerCommand inspect.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    nginx_inspect = [
        {
            "Id": "89aee99dfc2b",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "nginx",
                    "maintainer": "NGINX Docker Maintainers <docker-maint@nginx.com>",
                }
            },
            "ImageManifestDescriptor": {
                "annotations": {
                    "org.opencontainers.image.version": "1.29.6",
                }
            },
        }
    ]
    shell_header = (
        "export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin; "
        "export LC_ALL=C.UTF-8; export LANGUAGE=; "
        "docker inspect 89aee99dfc2b 2>&1\n"
    )

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("Compose", "doContainerCommand"):
            return "/tmp/bgstatusSOhiV3"
        if (service, method) == ("Exec", "getOutput"):
            return {"running": False, "output": shell_header + json.dumps(nginx_inspect)}
        raise AssertionError((service, method, params))

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    result = await coordinator._fetch_optional_background_json(
        "Compose",
        "doContainerCommand",
        {"id": "89aee99dfc2b", "command": "inspect", "command2": ""},
    )

    assert result == nginx_inspect
    inspect = coordinator._normalize_compose_inspect_response(result)
    assert inspect is not None
    version = coordinator._extract_container_version({"image": "nginx:latest", **inspect})
    assert version == "1.29.6"


@pytest.mark.asyncio
async def test_fetch_optional_background_json_handles_inline_output(hass, config_entry) -> None:
    """OMV may return command output inline instead of via a background task filename.

    If doContainerCommand returns {"output": "<json>", "running": false} directly,
    the JSON inside output must be parsed and returned so labels are accessible.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    inspect_inline = [
        {
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "web",
                    "org.opencontainers.image.version": "1.35.4",
                }
            }
        }
    ]

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("Compose", "doContainerCommand"):
            # Inline response instead of background-task filename
            return {"output": json.dumps(inspect_inline), "running": False}
        raise AssertionError((service, method, params))

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    result = await coordinator._fetch_optional_background_json(
        "Compose",
        "doContainerCommand",
        {"id": "ctr-nginx", "command": "inspect", "command2": ""},
    )

    assert result == inspect_inline
    inspect = coordinator._normalize_compose_inspect_response(result)
    assert inspect is not None
    assert isinstance(inspect.get("Config"), dict)
    version = coordinator._extract_container_version({"image": "nginx:latest", **inspect})
    assert version == "1.35.4"


@pytest.mark.asyncio
async def test_fetch_optional_background_json_handles_raw_json_string(hass, config_entry) -> None:
    """A raw JSON string returned directly must be parsed, not treated as a filename."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    inspect_data = [{"Config": {"Labels": {"org.opencontainers.image.version": "1.35.4"}}}]

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("Compose", "doContainerCommand"):
            # Raw JSON string - not a filename
            return json.dumps(inspect_data)
        raise AssertionError((service, method, params))

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    result = await coordinator._fetch_optional_background_json(
        "Compose",
        "doContainerCommand",
        {"id": "ctr-nginx", "command": "inspect", "command2": ""},
    )

    assert result == inspect_data
    inspect = coordinator._normalize_compose_inspect_response(result)
    assert inspect is not None
    version = coordinator._extract_container_version({"image": "nginx:latest", **inspect})
    assert version == "1.35.4"


@pytest.mark.asyncio
async def test_compose_inspect_targets_includes_containers_without_project_key(hass, config_entry) -> None:
    """Containers with no project_key must still be inspect targets when selected_projects is set.

    filter_data_by_selection() keeps project_key='' containers through the
    projects filter (they are still shown in HA).  _compose_inspect_targets()
    must behave identically so those containers also receive inspect calls and
    get a proper version string.
    """

    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()

    options = {
        CONF_SELECTED_CONTAINERS: ["nginx"],
        CONF_SELECTED_COMPOSE_PROJECTS: ["paperless"],
    }
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options=options,
    )
    patched_entry.add_to_hass(hass)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        patched_entry,
        api,
        scan_interval=60,
    )

    compose = [
        # nginx: selected in selected_containers, but project_key is empty
        {"container_key": "nginx", "name": "nginx", "project_key": ""},
        # paperless-app: selected via project
        {"container_key": "ctr-paperless-app", "name": "paperless-app", "project_key": "paperless"},
        # other: not selected at all
        {"container_key": "other", "name": "other", "project_key": "other-project"},
    ]
    targets = coordinator._compose_inspect_targets(compose)
    target_keys = [c["container_key"] for c in targets]

    # nginx must be a target despite empty project_key (matches selected_containers AND
    # passes the project filter because project_key is empty)
    assert "nginx" in target_keys
    # paperless-app is in both selected_containers (no) but its project is selected
    # → actually NOT in selected_containers so filtered out at step 1
    assert "ctr-paperless-app" not in target_keys
    # other is in neither selection
    assert "other" not in target_keys


@pytest.mark.asyncio
async def test_normalize_compose_keys_by_name_stable_across_container_recreate(hass, config_entry) -> None:
    """container_key must stay stable when a container is recreated (Issue #71).

    Docker/compose assigns a brand-new container id on every recreate (e.g.
    image pull + `compose down && up`), while the compose-assigned name is
    unchanged. Keying entities/selections on the ephemeral id caused selected
    containers to silently disappear and their entities to be re-created
    (losing custom names / enabled state) on every image update.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()

    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    before = coordinator._normalize_compose(
        {"data": [{"id": "abc123", "name": "paperless-app", "project": "paperless", "service": "webserver"}]}
    )
    # Container recreated with a new runtime id (e.g. after an image pull) but the same name.
    after = coordinator._normalize_compose(
        {"data": [{"id": "def456", "name": "paperless-app", "project": "paperless", "service": "webserver"}]}
    )

    assert before[0]["container_key"] == "paperless-app"
    assert before[0]["container_key"] == after[0]["container_key"]
    # The raw runtime id is still tracked separately for docker commands.
    assert before[0]["container_id"] == "abc123"
    assert after[0]["container_id"] == "def456"


@pytest.mark.asyncio
async def test_compose_volume_normalization_skips_bind_mounts_and_parses_data_size(hass, config_entry) -> None:
    """Test bind mounts are ignored while real volumes keep parsed sizes."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    volumes = coordinator._normalize_compose_volumes(
        [],
        [
            {
                "container_key": "ctr-nginx",
                "name": "nginx",
                "project_key": "web",
                "project_name": "web",
                "image": "nginx:stable",
                "version": "1.27.4",
                "mounts": [
                    {
                        "Type": "bind",
                        "Source": "/srv/templates",
                        "Destination": "/etc/nginx/templates",
                    }
                ],
            },
            {
                "container_key": "ctr-vaultwarden",
                "name": "vaultwarden",
                "project_key": "vaultwarden",
                "project_name": "vaultwarden",
                "image": "vaultwarden/server:latest",
                "version": "1.33.2",
                "mounts": [
                    {
                        "Type": "volume",
                        "Name": "vaultwarden_data",
                        "Destination": "/data",
                        "Data": "4.8 GiB",
                    }
                ],
            },
        ],
    )

    assert [volume["volume_key"] for volume in volumes] == ["ctr-vaultwarden:vaultwarden_data"]
    assert volumes[0]["size_gb"] == 5.2
    assert volumes[0]["container_name"] == "vaultwarden"


@pytest.mark.asyncio
async def test_compose_volume_normalization_omv7_string_mounts(hass, config_entry) -> None:
    """OMV7 returns mounts as plain strings; volumes must be created and sized correctly."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    # OMV7 getContainerList: mounts is a plain string (named volume or bind path)
    compose = [
        {
            "container_key": "vaultwarden",
            "name": "vaultwarden",
            "project_key": "vaultwarden",
            "project_name": "vaultwarden",
            "image": "vaultwarden/server:latest",
            "version": "1.33.2",
            "mounts": "vaultwarden_data",  # OMV7: plain string
        },
        {
            "container_key": "nginx-web-1",
            "name": "nginx-web-1",
            "project_key": "web",
            "project_name": "web",
            "image": "nginx:stable",
            "version": "stable",
            "mounts": "/docker-data/nginx/templates",  # bind mount path — must be skipped
        },
    ]
    # Native volume records from getVolumesBg (raw bytes as returned by OMV7)
    native_volumes_response = {
        "total": 1,
        "data": [
            {
                "name": "vaultwarden_data",
                "size": 312115,
                "mountpoint": "/var/lib/docker/volumes/vaultwarden_data/_data",
                "driver": "local",
            }
        ],
    }

    volumes = coordinator._normalize_compose_volumes(native_volumes_response, compose)

    # The named volume must produce one entity; the bind-mount path must be dropped
    assert [v["volume_key"] for v in volumes] == ["vaultwarden:vaultwarden_data"]
    assert volumes[0]["container_name"] == "vaultwarden"
    assert volumes[0]["mountpoint"] == "/var/lib/docker/volumes/vaultwarden_data/_data"
    # 312115 bytes → must NOT be rounded to 0.0; expect a small positive value
    assert volumes[0]["size_gb"] is not None
    assert volumes[0]["size_gb"] > 0


@pytest.mark.asyncio
async def test_compose_volume_normalization_omv7_string_mounts_fallback(hass, config_entry) -> None:
    """When getVolumesBg returns nothing, the string-mount fallback still creates records."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    compose = [
        {
            "container_key": "vaultwarden",
            "name": "vaultwarden",
            "project_key": "vaultwarden",
            "project_name": "vaultwarden",
            "image": "vaultwarden/server:latest",
            "version": "1.33.2",
            "mounts": "vaultwarden_data",
        },
    ]

    # No native volumes (empty response → fallback path)
    volumes = coordinator._normalize_compose_volumes([], compose)

    assert [v["volume_key"] for v in volumes] == ["vaultwarden:vaultwarden_data"]
    assert volumes[0]["container_name"] == "vaultwarden"
    # No size data available in the fallback
    assert volumes[0]["size_gb"] is None


@pytest.mark.asyncio
async def test_fetch_optional_background_json_parses_exec_output(hass, config_entry) -> None:
    """Test OMV background helpers resolve Exec.getOutput JSON payloads."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("Compose", "getVolumesBg"):
            return {"filename": "bg-volumes.json"}
        if (service, method) == ("Exec", "getOutput"):
            return {
                "running": False,
                "output": '{"total":1,"data":[{"name":"vaultwarden_data"}]}',
            }
        raise AssertionError((service, method, params))

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    response = await coordinator._fetch_optional_background_json(
        "Compose",
        "getVolumesBg",
        {"start": 0, "limit": -1},
    )

    assert response == {"total": 1, "data": [{"name": "vaultwarden_data"}]}


@pytest.mark.asyncio
async def test_coordinator_uses_legacy_smart_method_for_omv6(hass, config_entry) -> None:
    """Test OMV6 falls back to Smart.getList."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "6.9.0"},
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getList"): {"data": []},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)

    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    await coordinator.async_init({"hostname": "nas", "version": "6.9.0"})

    await coordinator._async_update_data()

    assert any(call.args[:2] == ("Smart", "getList") for call in api.async_call.await_args_list)


@pytest.mark.asyncio
async def test_coordinator_falls_back_when_smart_get_list_bg_returns_task_id(hass, config_entry) -> None:
    """Test OMV7+ falls back to Smart.getList when getListBg returns a task id."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [{"devicename": "sda", "canonicaldevicefile": "/dev/sda"}],
            ("Smart", "getListBg"): "task-123",
            ("Smart", "getList"): {"data": [{"devicename": "sda", "temperature": 32, "overallstatus": "GOOD"}]},
            ("Smart", "getAttributes"): [],
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)

    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["disk"][0]["overallstatus"] == "GOOD"
    assert any(call.args[:2] == ("Smart", "getListBg") for call in api.async_call.await_args_list)
    assert any(call.args == ("Smart", "getList", {"start": 0, "limit": 100}) for call in api.async_call.await_args_list)


@pytest.mark.asyncio
async def test_coordinator_exposes_unfiltered_inventory_but_filters_runtime_data(hass, config_entry) -> None:
    """Test live inventory stays unfiltered while runtime data honors saved selections."""
    config_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={
            CONF_SELECTED_DISKS: ["sda"],
            CONF_SELECTED_FILESYSTEMS: ["fs-1"],
            CONF_SELECTED_SERVICES: ["ssh"],
            CONF_SELECTED_NETWORK_INTERFACES: ["net-1"],
            CONF_SELECTED_RAIDS: ["md0"],
            CONF_SELECTED_ZFS_POOLS: ["tank"],
            CONF_SELECTED_COMPOSE_PROJECTS: ["paperless"],
            CONF_SELECTED_CONTAINERS: ["ctr-paperless-app"],
        },
    )
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()

    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    coordinator.data = coordinator.filter_data_by_selection(
        {
            "hwinfo": {},
            "disk": [
                {"disk_key": "sda", "devicename": "sda"},
                {"disk_key": "sdb", "devicename": "sdb"},
                {"disk_key": "md0", "devicename": "md0", "israid": True, "is_logical": True},
            ],
            "fs": [
                {"uuid": "fs-1", "disk_key": "sda"},
                {"uuid": "fs-2", "disk_key": "sdb"},
            ],
            "service": [{"name": "ssh"}, {"name": "smb"}],
            "network": [{"uuid": "net-1"}, {"uuid": "net-2"}],
            "raid": [{"device": "md0"}, {"device": "md1"}],
            "zfs": [{"name": "tank"}, {"name": "backup"}],
            "smart": [],
            "compose": [
                {
                    "container_key": "ctr-paperless-app",
                    "name": "paperless-app",
                    "project_key": "paperless",
                },
                {
                    "container_key": "ctr-web-nginx",
                    "name": "nginx",
                    "project_key": "web",
                },
            ],
            "compose_projects": [
                {"project_key": "paperless", "name": "paperless", "container_total": 1},
                {"project_key": "web", "name": "web", "container_total": 1},
            ],
            "compose_volumes": [
                {"volume_key": "ctr-paperless-app:data", "container_key": "ctr-paperless-app"},
                {"volume_key": "ctr-web-nginx:cache", "container_key": "ctr-web-nginx"},
            ],
            "kvm": [],
        },
        config_entry.options,
    )
    coordinator._inventory_source = {
        "disk": [
            {"disk_key": "sda", "devicename": "sda", "model": "Disk A"},
            {"disk_key": "sdb", "devicename": "sdb", "model": "Disk B"},
            {"disk_key": "md0", "devicename": "md0", "model": "Linux MD RAID", "israid": True},
        ],
        "fs": [
            {"uuid": "fs-1", "label": "data"},
            {"uuid": "fs-2", "label": "backup"},
        ],
        "service": [{"name": "ssh", "title": "SSH"}, {"name": "smb", "title": "SMB"}],
        "network": [{"uuid": "net-1", "devicename": "eth0"}, {"uuid": "net-2", "devicename": "eth1"}],
        "raid": [{"device": "md0"}, {"device": "md1"}],
        "zfs": [{"name": "tank"}, {"name": "backup"}],
        "compose": [
            {
                "container_key": "ctr-paperless-app",
                "name": "paperless-app",
                "image": "ghcr.io/paperless-ngx/paperless-ngx:latest",
                "project_key": "paperless",
                "project_name": "paperless",
            },
            {
                "container_key": "ctr-web-nginx",
                "name": "nginx",
                "image": "nginx:stable",
                "project_key": "web",
                "project_name": "web",
            },
        ],
        "compose_projects": [
            {"project_key": "paperless", "name": "paperless", "container_total": 1},
            {"project_key": "web", "name": "web", "container_total": 1},
        ],
        "compose_volumes": [
            {"volume_key": "ctr-paperless-app:data", "container_key": "ctr-paperless-app"},
            {"volume_key": "ctr-web-nginx:cache", "container_key": "ctr-web-nginx"},
        ],
    }

    inventory = coordinator.get_live_inventory()

    assert [item["value"] for item in inventory[CONF_SELECTED_DISKS]] == ["md0", "sda", "sdb"]
    assert [disk["disk_key"] for disk in coordinator.data["disk"]] == ["sda", "md0"]
    assert [filesystem["uuid"] for filesystem in coordinator.data["fs"]] == ["fs-1"]
    assert [item["value"] for item in inventory[CONF_SELECTED_CONTAINERS]] == [
        "ctr-paperless-app",
        "ctr-web-nginx",
    ]
    assert [container["container_key"] for container in coordinator.data["compose"]] == ["ctr-paperless-app"]
    assert [project["project_key"] for project in coordinator.data["compose_projects"]] == ["paperless"]
    assert [volume["volume_key"] for volume in coordinator.data["compose_volumes"]] == ["ctr-paperless-app:data"]


@pytest.mark.asyncio
async def test_coordinator_treats_empty_raid_selection_as_unfiltered_for_md_devices(hass, config_entry) -> None:
    """Test new md RAID resources are not hidden by an explicit empty selected_raids list."""
    config_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={
            CONF_SELECTED_DISKS: ["sda"],
            CONF_SELECTED_RAIDS: [],
        },
    )
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()

    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    filtered = coordinator.filter_data_by_selection(
        {
            "hwinfo": {},
            "disk": [
                {"disk_key": "sda", "devicename": "sda"},
                {"disk_key": "md0", "devicename": "md0", "israid": True, "is_logical": True},
            ],
            "fs": [],
            "service": [],
            "network": [],
            "raid": [{"device": "md0", "disk_key": "md0", "health": "clean"}],
            "zfs": [],
            "smart": [],
            "compose": [],
            "compose_projects": [],
            "compose_volumes": [],
            "kvm": [],
            "gpu": {},
        },
        config_entry.options,
    )

    assert [disk["disk_key"] for disk in filtered["disk"]] == ["sda", "md0"]
    assert [raid["device"] for raid in filtered["raid"]] == ["md0"]


@pytest.mark.asyncio
async def test_filesystem_mapping_uses_parent_and_canonical_device_files(hass, config_entry) -> None:
    """Test filesystem to disk mapping uses path hints and ZFS size fallback."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "devicefile": "/dev/sda",
            "canonicaldevicefile": "/dev/sda",
        },
        {
            "disk_key": "nvme0n1",
            "devicename": "nvme0n1",
            "devicefile": "/dev/nvme0n1",
            "canonicaldevicefile": "/dev/nvme0n1",
        },
        {
            "disk_key": "sdc",
            "devicename": "sdc",
            "devicefile": "/dev/sdc",
            "canonicaldevicefile": "/dev/sdc",
            "total_size_gb": 2000.4,
        },
    ]

    filesystems = coordinator._normalize_filesystems(
        [
            {
                "uuid": "fs-1",
                "type": "ext4",
                "devicefile": "/dev/sda1",
                "canonicaldevicefile": "/dev/sda1",
                "parentdevicefile": "/dev/sda",
                "available": 10 * 1073741824,
                "size": 20 * 1073741824,
                "percentage": 50,
            },
            {
                "uuid": "fs-2",
                "type": "ext4",
                "devicefile": "/dev/nvme0n1p2",
                "canonicaldevicefile": "/dev/nvme0n1p2",
                "available": 15 * 1073741824,
                "size": 30 * 1073741824,
                "percentage": 50,
            },
            {
                "type": "zfs",
                "devicename": "BigData",
                "devicefile": "BigData",
                "canonicaldevicefile": "BigData",
                "label": "BigData",
                "mounted": True,
                "available": 1660262557941.76,
                "size": 1930845497589.76,
                "percentage": 14,
                "mountpoint": "/BigData",
            },
        ],
        disks,
    )

    assert filesystems[0]["disk_key"] == "sda"
    assert filesystems[1]["disk_key"] == "nvme0n1"
    assert filesystems[2]["disk_key"] == "sdc"
    assert filesystems[2]["mountdir"] == "/BigData"


@pytest.mark.asyncio
async def test_coordinator_maps_omv8_style_zfs_pool_to_disk(hass, config_entry) -> None:
    """Test OMV8 ZFS pools attach to the matching disk device instead of the hub."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [
                {
                    "type": "zfs",
                    "devicename": "BigData",
                    "devicefile": "BigData",
                    "canonicaldevicefile": "BigData",
                    "label": "BigData",
                    "mounted": True,
                    "available": 1660262557941.76,
                    "size": 1930845497589.76,
                    "percentage": 14,
                    "mountpoint": "/BigData",
                }
            ],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [
                {
                    "devicename": "sdc",
                    "canonicaldevicefile": "/dev/sdc",
                    "devicefile": "/dev/sdc",
                    "model": "QEMU HARDDISK",
                    "size": "2000398934016",
                },
                {
                    "devicename": "sdd",
                    "canonicaldevicefile": "/dev/sdd",
                    "devicefile": "/dev/sdd",
                    "model": "QEMU HARDDISK",
                    "size": "1000204886016",
                },
            ],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("Smart", "getAttributes"): {"data": []},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): {
                "data": [
                    {
                        "available": 1660262557941.76,
                        "expanded": True,
                        "icon": "images/raid.png",
                        "id": "root/pool-BigData",
                        "mountpoint": "/BigData",
                        "name": "BigData",
                        "origin": "n/a",
                        "path": "BigData",
                        "size": 1930845497589.76,
                        "state": "ONLINE",
                        "status": "OK",
                        "type": "Pool",
                        "used": 270582939648,
                        "usedpercent": 14.01370228668031,
                    }
                ],
                "total": 1,
            },
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["fs"][0]["disk_key"] == "sdc"
    assert data["zfs"][0]["disk_key"] == "sdc"


@pytest.mark.asyncio
async def test_coordinator_filters_omv8_pool_tree_levels_to_top_level_pools(hass, config_entry) -> None:
    """OMV8 listPools returns one record per tree level; only true pools remain (Issue #113)."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    # Mirrors bafforosso's diagnostics: 1 pool + 8 datasets, all with lastscrub,
    # all mapped to disk_key=sdb via parentdevicefile (Issue #113).
    raw_pool_records = [
        {
            "name": "pool1",
            "mountpoint": "/mnt/pool1",
            "size": 23983.1e9,
            "alloc": 15294.0e9,
            "free": 8689.1e9,
            "capacity": 64.0,
        },
        {"name": "pool1", "mountpoint": "/mnt/pool1", "size": None, "alloc": None, "free": None, "capacity": None},
        {
            "name": "backups",
            "mountpoint": "/mnt/pool1/backups",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "bafforosso",
            "mountpoint": "/mnt/pool1/bafforosso",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "containers",
            "mountpoint": "/mnt/pool1/containers",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "immich",
            "mountpoint": "/mnt/pool1/containers/immich",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "paperless-ngx",
            "mountpoint": "/mnt/pool1/containers/paperless-ngx",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "proxmox",
            "mountpoint": "/mnt/pool1/proxmox",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
        {
            "name": "share",
            "mountpoint": "/mnt/pool1/share",
            "size": None,
            "alloc": None,
            "free": None,
            "capacity": None,
        },
    ]

    disks = [
        {"disk_key": "sdb", "devicename": "sdb", "devicefile": "/dev/sdb", "canonicaldevicefile": "/dev/sdb"},
        {"disk_key": "sdc", "devicename": "sdc", "devicefile": "/dev/sdc", "canonicaldevicefile": "/dev/sdc"},
    ]
    filesystems = [
        {"type": "zfs", "mountdir": "/mnt/pool1", "disk_key": "sdb", "label": "pool1"},
    ]

    pools = coordinator._normalize_zfs_pools(raw_pool_records, filesystems, disks)

    # No dataset record may survive: every remaining pool's mountpoint must
    # not be a strict subpath of another record (the dataset filter).
    surviving_mountpoints = {p["mountpoint"].rstrip("/") for p in pools}
    for mp in surviving_mountpoints:
        assert not any(
            other != mp and mp.startswith(other + "/")
            for other in {p["mountpoint"].rstrip("/") for p in raw_pool_records}
        ), f"dataset-level record survived: {mp}"

    # The top-level pool(s) survive; dataset names are gone.
    assert "pool1" in {p["name"] for p in pools}
    assert len(pools) >= 1
    dataset_names = {"backups", "bafforosso", "containers", "immich", "paperless-ngx", "proxmox", "share"}
    assert not dataset_names & {p["name"] for p in pools}


@pytest.mark.asyncio
async def test_zfs_filesystems_excluded_from_disk_storage_metrics(hass, config_entry) -> None:
    """ZFS filesystems must not project storage metrics/labels onto a member disk (Issue #113)."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disks = [
        {"disk_key": "sdb", "devicename": "sdb", "storage_label": None, "used_size_gb": None, "storage_source": None},
    ]
    filesystems = [
        {
            "type": "zfs",
            "disk_key": "sdb",
            "label": "pool1",
            "mountdir": "/mnt/pool1",
            "size": 23983.1,
            "used": 15294.0,
            "available": 8689.1,
            "percentage": 64.0,
            "free_percentage": 36.0,
        },
        {
            "type": "ext4",
            "disk_key": "sdb",
            "label": "/boot",
            "mountdir": "/boot",
            "size": 8.0,
            "used": 2.0,
            "available": 6.0,
            "percentage": 25.0,
            "free_percentage": 75.0,
        },
    ]

    coordinator._apply_storage_metrics(disks, filesystems)

    # The ZFS filesystem is skipped; the ext4 /boot filesystem wins.
    assert disks[0]["storage_source"] == "filesystem"
    assert disks[0]["storage_label"] == "/boot"
    assert disks[0]["used_size_gb"] == 2.0


@pytest.mark.asyncio
async def test_coordinator_creates_synthetic_md_devices_and_maps_zfs(hass, config_entry) -> None:
    """Test md arrays are synthesized from filesystems and reused by RAID/ZFS mapping."""
    config_entry.add_to_hass(hass)
    api = Mock()

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {},
            ("FileSystemMgmt", "enumerateFilesystems"): [
                {
                    "uuid": "fs-md127",
                    "label": "bigdata",
                    "type": "ext4",
                    "mounted": True,
                    "devicefile": "/dev/md127",
                    "canonicaldevicefile": "/dev/md127",
                    "parentdevicefile": "/dev/md127",
                    "available": 100 * 1000000000,
                    "size": 200 * 1000000000,
                    "percentage": 50,
                    "mountdir": "/srv/bigdata",
                }
            ],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [
                {"devicename": "sdd", "canonicaldevicefile": "/dev/sdd", "devicefile": "/dev/sdd"},
                {"devicename": "sde", "canonicaldevicefile": "/dev/sde", "devicefile": "/dev/sde"},
            ],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("Smart", "getAttributes"): {"data": []},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [
                {
                    "name": "bigdata",
                    "state": "ONLINE",
                    "mountpoint": "/srv/bigdata",
                    "size": "200 GB",
                    "alloc": "100 GB",
                    "free": "100 GB",
                    "capacity": 50,
                }
            ],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    md_disk = next(disk for disk in data["disk"] if disk["disk_key"] == "md127")
    assert md_disk["israid"] is True
    # The pool now has its own device (Issue #113), so the md device reflects its
    # own ext4 filesystem metrics rather than the pool's projected metrics.
    assert md_disk["storage_source"] == "filesystem"
    assert md_disk["used_size_gb"] == 100.0
    assert md_disk["free_size_gb"] == 100.0
    assert data["fs"][0]["disk_key"] == "md127"
    assert data["raid"][0]["device"] == "md127"
    assert data["raid"][0]["health"] == "clean"
    assert data["zfs"][0]["disk_key"] == "md127"


@pytest.mark.asyncio
async def test_zfs_pool_mapping_accepts_child_mountpoints(hass, config_entry) -> None:
    """Test ZFS pools can map to a disk through child filesystem mountpoints."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disk_key = coordinator._map_zfs_pool_to_disk(
        "/tank",
        "tank",
        [
            {
                "mountdir": "/tank/media",
                "label": "media",
                "disk_key": "sdc",
            }
        ],
        [],
        {},
    )

    assert disk_key == "sdc"


@pytest.mark.asyncio
async def test_zfs_pool_mapping_uses_origin_or_id_device_references(hass, config_entry) -> None:
    """Test ZFS pools can map directly via origin/id device references."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disk_key = coordinator._map_zfs_pool_to_disk(
        "/tank",
        "tank",
        [],
        [
            {
                "disk_key": "sdc",
                "devicename": "sdc",
                "devicefile": "/dev/sdc",
                "canonicaldevicefile": "/dev/sdc",
                "total_size_gb": 2000.4,
            }
        ],
        {"id": "/dev/sdc", "size": "2000398934016"},
    )

    assert disk_key == "sdc"


@pytest.mark.asyncio
async def test_zfs_pool_metrics_not_projected_onto_member_disk(hass, config_entry) -> None:
    """A ZFS pool's metrics must not be projected onto a member disk (Issue #113).

    A pool spans a set of member disks and now has its own logical device, so
    ``_apply_storage_metrics`` must leave member disks carrying only their own
    filesystem metrics — the pool's ``storage_label``/``storage_source`` used to
    be merged into the first member, renaming the physical disk.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disks = [
        {
            "disk_key": "sdb",
            "devicename": "sdb",
            "devicefile": "/dev/sdb",
            "canonicaldevicefile": "/dev/sdb",
            "storage_source": None,
            "storage_label": None,
        }
    ]
    filesystems = [
        {
            "disk_key": "sdb",
            "label": "data",
            "mountdir": "/srv/data",
            "uuid": "fs-1",
            "size": 500.0,
            "used": 100.0,
            "available": 400.0,
            "percentage": 20.0,
            "free_percentage": 80.0,
        }
    ]

    coordinator._apply_storage_metrics(disks, filesystems)

    disk = disks[0]
    # The member disk keeps its own filesystem metrics, never the pool's.
    assert disk["storage_source"] == "filesystem"
    assert disk["storage_label"] == "data"


@pytest.mark.asyncio
async def test_numeric_string_sizes_are_treated_as_bytes(hass, config_entry) -> None:
    """Test raw numeric size strings are interpreted as bytes instead of GB."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    assert coordinator._coerce_storage_gb("2000398934016") == 2000.4


@pytest.mark.asyncio
async def test_container_version_falls_back_to_image_tag(hass, config_entry) -> None:
    """Test container version falls back to the image tag when labels are unavailable."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    assert coordinator._extract_container_version({"image": "vaultwarden/server:1.33.2"}) == "1.33.2"


@pytest.mark.asyncio
async def test_cleanup_removes_deselected_entities_and_child_devices(hass, coordinator, config_entry) -> None:
    """Test stale registry entries are removed when resources are deselected."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    stale_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{config_entry.entry_id}:disk:sdx")},
        name="Disk sdx",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "sensor",
        f"{config_entry.entry_id}-disk_used_size-sdx",
        config_entry=config_entry,
        device_id=stale_device.id,
        original_name="sdx Used Size",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "binary_sensor",
        f"{config_entry.entry_id}-service-smb",
        config_entry=config_entry,
        original_name="SMB Service",
    )
    stale_project = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{config_entry.entry_id}:compose_project:legacy")},
        name="Compose legacy",
    )
    stale_container = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{config_entry.entry_id}:container:legacy-app")},
        via_device_id=stale_project.id,
        name="legacy-app",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "sensor",
        f"{config_entry.entry_id}-compose_project_total-legacy",
        config_entry=config_entry,
        device_id=stale_project.id,
        original_name="legacy containers total",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "sensor",
        f"{config_entry.entry_id}-container_state-legacy-app",
        config_entry=config_entry,
        device_id=stale_container.id,
        original_name="legacy-app state",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "button",
        f"{config_entry.entry_id}-compose_up-paperless",
        config_entry=config_entry,
        original_name="legacy paperless up",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "button",
        f"{config_entry.entry_id}-98-compose_image_prune",
        config_entry=config_entry,
        original_name="docker image prune",
    )

    coordinator.data["service"] = [{"name": "ssh", "title": "SSH", "running": True}]

    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)

    assert (
        entity_registry.async_get_entity_id(
            DOMAIN,
            "sensor",
            f"{config_entry.entry_id}-disk_used_size-sdx",
        )
        is None
    )
    assert (
        entity_registry.async_get_entity_id(
            DOMAIN,
            "binary_sensor",
            f"{config_entry.entry_id}-service-smb",
        )
        is None
    )
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{config_entry.entry_id}:disk:sdx"), config_entry.entry_id
        )
        is None
    )
    assert (
        entity_registry.async_get_entity_id(
            "button",
            DOMAIN,
            f"{config_entry.entry_id}-compose_up-paperless",
        )
        is None
    )
    assert (
        entity_registry.async_get_entity_id(
            "button",
            DOMAIN,
            f"{config_entry.entry_id}-98-compose_image_prune",
        )
        is None
    )
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{config_entry.entry_id}:compose_project:legacy"), config_entry.entry_id
        )
        is None
    )
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{config_entry.entry_id}:container:legacy-app"), config_entry.entry_id
        )
        is None
    )


@pytest.mark.asyncio
async def test_cleanup_skips_prune_when_disk_inventory_degraded(hass, coordinator, config_entry) -> None:
    """Issue #118: a degraded disk fetch must not delete registered disk entries.

    ``_fetch_or_empty`` swallows an OMVApiError into ``[]``, which leaves the
    incoming inventory looking empty even though the disk is still there.
    Pruning against that partial result removed live devices/entities; the
    cleanup must skip the refresh instead.
    """
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    disk_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{config_entry.entry_id}:disk:sda")},
        name="Disk sda",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "sensor",
        f"{config_entry.entry_id}-disk_used_size-sda",
        config_entry=config_entry,
        device_id=disk_device.id,
        original_name="sda Used Size",
    )

    async def _degraded_disk_call(service, method, params=None, **kwargs):
        if (service, method) == ("DiskMgmt", "enumerateDevices"):
            raise OMVApiError("DiskMgmt.enumerateDevices unavailable")
        return await _success_async_call(service, method, params, **kwargs)

    coordinator.api.async_call = AsyncMock(side_effect=_degraded_disk_call)

    data = await coordinator._async_update_data()
    coordinator.data = data

    assert data["disk"] == []
    assert "disk" in coordinator.degraded_collections

    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)

    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{config_entry.entry_id}:disk:sda"), config_entry.entry_id
    )
    assert (
        entity_registry.async_get_entity_id(
            DOMAIN,
            "sensor",
            f"{config_entry.entry_id}-disk_used_size-sda",
        )
        is not None
    )


@pytest.mark.asyncio
async def test_cleanup_prunes_after_inventory_recovers_and_confirms_removal(hass, coordinator, config_entry) -> None:
    """Issue #118 regression: a disk omitted for one refresh then reappearing survives.

    The disk drops out of exactly one (degraded) refresh, is back in the next
    complete refresh, and only gets pruned once a *complete* inventory reports
    it as genuinely gone.
    """
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    disk_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{config_entry.entry_id}:disk:sda")},
        name="Disk sda",
    )
    entity_registry.async_get_or_create(
        DOMAIN,
        "sensor",
        f"{config_entry.entry_id}-disk_used_size-sda",
        config_entry=config_entry,
        device_id=disk_device.id,
        original_name="sda Used Size",
    )

    mode = {"disk": "ok"}

    async def _mode_call(service, method, params=None, **kwargs):
        if (service, method) == ("DiskMgmt", "enumerateDevices"):
            if mode["disk"] == "error":
                raise OMVApiError("DiskMgmt.enumerateDevices unavailable")
            if mode["disk"] == "empty":
                return []
        return await _success_async_call(service, method, params, **kwargs)

    coordinator.api.async_call = AsyncMock(side_effect=_mode_call)

    # 1. Complete refresh that still reports the disk: nothing is pruned.
    coordinator._disk_inventory_last_poll = None  # expire the disk cache: this refresh hits DiskMgmt
    data = await coordinator._async_update_data()
    coordinator.data = data
    assert [disk["disk_key"] for disk in data["disk"]] == ["sda"]
    assert coordinator.degraded_collections == frozenset()
    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{config_entry.entry_id}:disk:sda"), config_entry.entry_id
    )

    # 2. Degraded refresh omits the disk entirely: the registry entry survives.
    mode["disk"] = "error"
    coordinator._disk_inventory_last_poll = None  # expire the disk cache: this refresh hits DiskMgmt
    data = await coordinator._async_update_data()
    coordinator.data = data
    assert data["disk"] == []
    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{config_entry.entry_id}:disk:sda"), config_entry.entry_id
    )
    assert (
        entity_registry.async_get_entity_id(
            DOMAIN,
            "sensor",
            f"{config_entry.entry_id}-disk_used_size-sda",
        )
        is not None
    )

    # 3. The disk reappears: still registered, no churn.
    mode["disk"] = "ok"
    coordinator._disk_inventory_last_poll = None  # expire the disk cache: this refresh hits DiskMgmt
    data = await coordinator._async_update_data()
    coordinator.data = data
    assert [disk["disk_key"] for disk in data["disk"]] == ["sda"]
    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{config_entry.entry_id}:disk:sda"), config_entry.entry_id
    )

    # 4. A verified complete inventory that no longer lists the disk does prune it.
    mode["disk"] = "empty"
    coordinator._disk_inventory_last_poll = None  # expire the disk cache: this refresh hits DiskMgmt
    data = await coordinator._async_update_data()
    coordinator.data = data
    assert data["disk"] == []
    assert coordinator.degraded_collections == frozenset()
    await _async_cleanup_stale_registry_entries(hass, config_entry, coordinator)
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{config_entry.entry_id}:disk:sda"), config_entry.entry_id
        )
        is None
    )


@pytest.mark.asyncio
async def test_cpu_temp_zero_is_filtered_to_none(hass, config_entry) -> None:
    """Test that a CPU temperature of 0°C (reported by VMs) is treated as no-data."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["hwinfo"]["cputemp"] is None
    assert any(call.args[:2] == ("CpuTemp", "get") for call in api.async_call.await_args_list)


@pytest.mark.asyncio
async def test_network_rates_are_calculated_from_previous_counters(hass, config_entry) -> None:
    """Test network rates use deltas between refreshes."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    responses = [
        [
            {
                "uuid": "net-1",
                "devicename": "eth0",
                "type": "ethernet",
                "stats": {"rx_bytes": 1000, "tx_bytes": 500},
            }
        ],
        [
            {
                "uuid": "net-1",
                "devicename": "eth0",
                "type": "ethernet",
                "stats": {"rx_bytes": 1600, "tx_bytes": 1100},
            }
        ],
    ]

    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    first = coordinator._normalize_network(responses[0])
    second = coordinator._normalize_network(responses[1])

    assert first[0]["rx"] == 0.0
    assert second[0]["rx"] == 0.0
    assert second[0]["tx"] == 0.0


@pytest.mark.asyncio
async def test_normalize_network_maps_ether_to_lowercase_mac(hass, config_entry) -> None:
    """Test the raw `ether` field becomes a lowercased `mac` field."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    records = coordinator._normalize_network(
        [
            {
                "uuid": "net-1",
                "devicename": "eth0",
                "type": "ethernet",
                "ether": "AA:BB:CC:DD:EE:FF",
                "wol": True,
            },
            {"uuid": "net-2", "devicename": "veth0", "type": "ethernet"},
        ]
    )

    assert records[0]["mac"] == "aa:bb:cc:dd:ee:ff"
    assert records[0]["wol"] is True
    assert records[1]["mac"] == ""


@pytest.mark.asyncio
async def test_smart_skips_getattributes_for_hotpluggable_disk(hass, config_entry) -> None:
    """SMART getAttributes must not be called for hotpluggable (USB) disks."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock(return_value=[])
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    # Simulate a USB stick: hotpluggable=True with a usb- by-id key
    disks = [
        {
            "disk_key": "usb-SanDisk_Ultra_12345-0:0",
            "devicename": "sdb",
            "canonicaldevicefile": "/dev/sdb",
            "devicefile": "/dev/sdb",
            "hotpluggable": True,
            "overallstatus": "unknown",
        }
    ]
    # Smart.getList returns one matching SMART record
    api.async_call = AsyncMock(
        return_value={"data": [{"devicename": "sdb", "temperature": 30, "overallstatus": "PASSED"}]}
    )
    coordinator.omv_version = 7

    await coordinator._async_fetch_smart(disks)

    # getAttributes must NOT have been called for the hotpluggable disk
    for call in api.async_call.await_args_list:
        assert not (len(call.args) >= 2 and call.args[0] == "Smart" and call.args[1] == "getAttributes"), (
            "getAttributes was called for a hotpluggable disk"
        )


@pytest.mark.asyncio
async def test_smart_does_not_skip_getattributes_for_non_hotpluggable_disk(hass, config_entry) -> None:
    """SMART getAttributes must still be called for regular (non-hotpluggable) disks."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "devicefile": "/dev/sda",
            "hotpluggable": False,
            "overallstatus": "unknown",
        }
    ]

    async def async_call(service, method, params=None, **kwargs):
        if method == "getListBg":
            return {"data": [{"devicename": "sda", "temperature": 35, "overallstatus": "PASSED"}]}
        if method == "getAttributes":
            return {"data": [{"attrname": "Raw_Read_Error_Rate", "rawvalue": "0"}]}
        return []

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator.omv_version = 8

    await coordinator._async_fetch_smart(disks)

    assert any(
        len(call.args) >= 2 and call.args[0] == "Smart" and call.args[1] == "getAttributes"
        for call in api.async_call.await_args_list
    ), "getAttributes was not called for a regular disk"


@pytest.mark.asyncio
async def test_smart_skips_getattributes_after_failure(hass, config_entry) -> None:
    """SMART getAttributes must be skipped on subsequent polls after an HTTP 500 failure."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "devicefile": "/dev/sda",
            "hotpluggable": False,
            "overallstatus": "unknown",
        }
    ]

    async def async_call_fail(service, method, params=None, **kwargs):
        if method in ("getListBg", "getList"):
            return {"data": [{"devicename": "sda", "temperature": 35, "overallstatus": "PASSED"}]}
        if method == "getAttributes":
            raise OMVConnectionError("OMV returned HTTP 500")
        return []

    api.async_call = AsyncMock(side_effect=async_call_fail)
    coordinator.omv_version = 8

    # First poll: getAttributes fails, device added to _smart_no_attributes
    await coordinator._async_fetch_smart(disks)
    assert "/dev/sda" in coordinator._smart_no_attributes

    api.async_call.reset_mock()

    # Second poll: getAttributes must NOT be called again
    await coordinator._async_fetch_smart(disks)
    for call in api.async_call.await_args_list:
        assert not (len(call.args) >= 2 and call.args[0] == "Smart" and call.args[1] == "getAttributes"), (
            "getAttributes was called again after a permanent failure"
        )


@pytest.mark.asyncio
async def test_smart_polling_disabled_skips_all_rpcs(hass, config_entry) -> None:
    """With SMART polling disabled no Smart RPC runs and disks keep no SMART data (#41)."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_POLLING_DISABLED: True},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock(return_value={"data": []})
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "devicefile": "/dev/sda",
            "hotpluggable": False,
            "overallstatus": "unknown",
        }
    ]

    records = await coordinator._async_collect_smart(disks)

    assert records == []
    assert "temperature" not in disks[0]
    for call in api.async_call.await_args_list:
        assert call.args[0] != "Smart", "no SMART RPC should run when polling is disabled"


@pytest.mark.asyncio
async def test_smart_interval_caches_between_polls(hass, config_entry) -> None:
    """SMART RPCs run once per interval; cached data is re-applied to disks in between (#41)."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        if method == "getListBg":
            return {"data": [{"devicename": "sda", "temperature": 35, "overallstatus": "PASSED"}]}
        if method == "getAttributes":
            return {"data": [{"attrname": "Raw_Read_Error_Rate", "rawvalue": "0"}]}
        return []

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    def make_disks() -> list[dict]:
        return [
            {
                "disk_key": "sda",
                "devicename": "sda",
                "canonicaldevicefile": "/dev/sda",
                "devicefile": "/dev/sda",
                "hotpluggable": False,
                "overallstatus": "unknown",
            }
        ]

    # First poll: live fetch populates the cache and the disk.
    disks1 = make_disks()
    await coordinator._async_collect_smart(disks1)
    smart_calls_first = sum(1 for c in api.async_call.await_args_list if c.args[0] == "Smart")
    assert smart_calls_first > 0
    assert disks1[0]["temperature"] == 35

    api.async_call.reset_mock()

    # Second poll within the interval: no SMART RPC, cache still applied to fresh disks.
    disks2 = make_disks()
    await coordinator._async_collect_smart(disks2)
    smart_calls_second = sum(1 for c in api.async_call.await_args_list if c.args[0] == "Smart")
    assert smart_calls_second == 0
    assert disks2[0]["temperature"] == 35
    assert disks2[0]["smart_attributes"] == {"Raw_Read_Error_Rate": "0"}


@pytest.mark.asyncio
async def test_disk_inventory_failure_is_flagged_and_not_cached(hass, config_entry) -> None:
    """A failed DiskMgmt fetch is flagged as degraded and never cached (Issues #115, #118).

    Caching the swallowed ``[]`` would hide every disk until the next SMART
    interval, and the stale-registry cleanup must see the inventory as degraded.
    """
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    disk = {"devicename": "sda", "canonicaldevicefile": "/dev/sda"}
    responses: list = [OMVApiError("DiskMgmt.enumerateDevices unavailable"), [disk]]

    async def async_call(service, method, params=None, **kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    assert await coordinator._async_fetch_disk_inventory() == []
    assert "disk" in coordinator.degraded_collections

    # Same SMART interval: the failed fetch must not be cached, so the disk comes back.
    # Mirror the per-refresh reset that _async_update_data performs.
    coordinator._degraded_collections.clear()
    assert await coordinator._async_fetch_disk_inventory() == [disk]
    assert api.async_call.await_count == 2


@pytest.mark.asyncio
async def test_filesystem_inventory_caches_between_polls(hass, config_entry) -> None:
    """FileSystemMgmt.enumerateFilesystems runs once per SMART interval; the cached
    records are served between polls so no blkid runs on the disks (Issue #134)."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    fs = {"devicename": "sda1", "fsname": "ext4", "mountdir": "/mnt/data"}

    async def async_call(service, method, params=None, **kwargs):
        if service == "FileSystemMgmt" and method == "enumerateFilesystems":
            return [fs]
        return []

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    # First poll: live fetch populates the cache.
    assert await coordinator._async_fetch_filesystems() == [fs]
    fs_calls = sum(1 for c in api.async_call.await_args_list if c.args[0] == "FileSystemMgmt")
    assert fs_calls == 1

    api.async_call.reset_mock()

    # Second poll within the interval: no RPC, cached records served.
    assert await coordinator._async_fetch_filesystems() == [fs]
    fs_calls_second = sum(1 for c in api.async_call.await_args_list if c.args[0] == "FileSystemMgmt")
    assert fs_calls_second == 0


@pytest.mark.asyncio
async def test_filesystem_inventory_failure_is_flagged_and_not_cached(hass, config_entry) -> None:
    """A failed FileSystemMgmt fetch is flagged as degraded and never cached (Issues #118, #134)."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    fs = {"devicename": "sda1", "fsname": "ext4", "mountdir": "/mnt/data"}
    responses: list = [OMVApiError("FileSystemMgmt.enumerateFilesystems unavailable"), [fs]]

    async def async_call(service, method, params=None, **kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    assert await coordinator._async_fetch_filesystems() == []
    assert "filesystem" in coordinator.degraded_collections

    # Same SMART interval: the failed fetch must not be cached, so the fs comes back.
    # Mirror the per-refresh reset that _async_update_data performs.
    coordinator._degraded_collections.clear()
    assert await coordinator._async_fetch_filesystems() == [fs]
    assert api.async_call.await_count == 2


@pytest.mark.asyncio
async def test_update_data_caches_filesystem_fetch(hass, config_entry) -> None:
    """Issue #134: two full updates within the SMART interval issue one
    enumerateFilesystems RPC (no per-scan blkid), and fs entities stay
    populated from the cached records on the second update."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    fs = {
        "uuid": "aaaa-bbbb-cccc-dddd",
        "devicefile": "/dev/sda1",
        "devicename": "sda1",
        "fsname": "ext4",
        "mountdir": "/mnt/data",
        "size": "100000000000",
        "available": "50000000000",
        "percentage": "50",
    }
    fs_calls = {"count": 0}

    async def async_call(service, method, params=None, **kwargs):
        if service == "System" and method == "getInformation":
            return {"hostname": "omv7", "version": "7.7.24-7"}
        if service == "FileSystemMgmt" and method == "enumerateFilesystems":
            fs_calls["count"] += 1
            return [fs]
        return []

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 7

    data1 = await coordinator._async_update_data()
    assert data1["fs"]
    assert fs_calls["count"] == 1

    data2 = await coordinator._async_update_data()
    assert data2["fs"], "cached raw records must keep fs entities populated"
    assert fs_calls["count"] == 1, "no second enumerateFilesystems RPC within the interval"


_NVME_SMARTCTL_OUTPUT = """\
=== START OF SMART DATA SECTION ===
SMART overall-health self-assessment test result: PASSED

SMART/Health Information (NVMe Log 0x02)
Critical Warning:                   0x00
Temperature:                        30 Celsius
Available Spare:                    100%
Available Spare Threshold:          10%
Percentage Used:                    98%
Data Units Read:                    585,673,910 [299 TB]
Data Units Written:                 1,892,791,876 [969 TB]
Host Read Commands:                 4,645,080,504
Host Write Commands:                28,673,242,799
Controller Busy Time:               202,838
Power Cycles:                       66
Power On Hours:                     24,222
Unsafe Shutdowns:                   26
Media and Data Integrity Errors:    0
Error Information Log Entries:      0
Warning  Comp. Temperature Time:    0
Critical Comp. Temperature Time:    0

Error Information (NVMe Log 0x01, 16 of 256 entries)
No Errors Logged
"""


def _make_smart_coordinator(hass, config_entry) -> OMVDataUpdateCoordinator:
    """Build a coordinator with a mocked API for SMART unit tests."""
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock(return_value={"data": []})
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    coordinator.omv_version = 8
    return coordinator


def test_parse_nvme_health_extracts_wear_and_data_units() -> None:
    """The NVMe health parser extracts all mapped fields from the issue's sample (#54)."""
    health = OMVDataUpdateCoordinator._parse_nvme_health(_NVME_SMARTCTL_OUTPUT)

    assert health == {
        "available_spare": 100,
        "available_spare_threshold": 10,
        "percentage_used": 98,
        "data_units_read": 585673910,
        "data_units_written": 1892791876,
        "power_on_hours": 24222,
        "unsafe_shutdowns": 26,
        "media_errors": 0,
    }


def test_parse_nvme_health_without_section_returns_empty() -> None:
    """ATA-only smartctl output (no NVMe health section) yields an empty map (#54)."""
    ata_only = "=== START OF SMART DATA SECTION ===\nSMART overall-health self-assessment test result: PASSED\n"
    assert OMVDataUpdateCoordinator._parse_nvme_health(ata_only) == {}
    assert OMVDataUpdateCoordinator._parse_nvme_health("") == {}


def test_parse_nvme_health_missing_lines_omit_keys() -> None:
    """Absent lines simply do not produce keys — no fabricated zeros (#54)."""
    text = "SMART/Health Information (NVMe Log 0x02)\nPercentage Used:  5%\n\nother stuff\n"
    assert OMVDataUpdateCoordinator._parse_nvme_health(text) == {"percentage_used": 5}


@pytest.mark.asyncio
async def test_smart_fetch_calls_extended_information_only_for_nvme(hass, config_entry) -> None:
    """Smart.getExtendedInformation is issued for NVMe devices only (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)

    async def async_call(service, method, params=None, **kwargs):
        if method == "getExtendedInformation":
            return _NVME_SMARTCTL_OUTPUT
        if method == "getAttributes":
            return {"data": []}
        return {"data": []}

    coordinator.api.async_call = AsyncMock(side_effect=async_call)
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "hotpluggable": False,
        },
        {
            "disk_key": "nvme0n1",
            "devicename": "nvme0n1",
            "canonicaldevicefile": "/dev/nvme0n1",
            "hotpluggable": False,
        },
    ]

    _, _, nvme_by_canonical = await coordinator._async_fetch_smart(disks)

    extended_calls = [
        call.args[2]["devicefile"]
        for call in coordinator.api.async_call.await_args_list
        if call.args[1] == "getExtendedInformation"
    ]
    assert extended_calls == ["/dev/nvme0n1"]
    assert nvme_by_canonical["/dev/nvme0n1"]["percentage_used"] == 98


@pytest.mark.asyncio
async def test_smart_extended_information_failure_skips_future_polls(hass, config_entry) -> None:
    """A permanently failing getExtendedInformation is skipped on later polls (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)

    async def async_call(service, method, params=None, **kwargs):
        if method == "getExtendedInformation":
            raise OMVApiError("RPC Smart.getExtendedInformation failed")
        return {"data": []}

    coordinator.api.async_call = AsyncMock(side_effect=async_call)
    disks = [
        {
            "disk_key": "nvme0n1",
            "devicename": "nvme0n1",
            "canonicaldevicefile": "/dev/nvme0n1",
            "hotpluggable": False,
        }
    ]

    await coordinator._async_fetch_smart(disks)
    assert "/dev/nvme0n1" in coordinator._smart_no_extended

    coordinator.api.async_call.reset_mock()
    await coordinator._async_fetch_smart(disks)
    for call in coordinator.api.async_call.await_args_list:
        assert call.args[1] != "getExtendedInformation", (
            "getExtendedInformation was called again after a permanent failure"
        )


@pytest.mark.asyncio
async def test_smart_fetch_keeps_value_column_for_wear_attributes(hass, config_entry) -> None:
    """The normalized SMART value column is kept for wear attributes (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)

    async def async_call(service, method, params=None, **kwargs):
        if method == "getAttributes":
            return {
                "data": [
                    {"attrname": "Wear_Leveling_Count", "rawvalue": "1200", "value": 97},
                    {"attrname": "Power_On_Hours", "rawvalue": "1234"},
                    {"attrname": "Power_Cycle_Count", "rawvalue": "10"},
                    {"attrname": "Current_Pending_Sector", "rawvalue": "1"},
                    {"attrname": "Offline_Uncorrectable", "rawvalue": "0"},
                    {"attrname": "Reported_Uncorrect", "rawvalue": "0"},
                    {"attrname": "CRC_Error_Count", "rawvalue": "2"},
                    {"attrname": "Unsafe_Shutdown_Count", "rawvalue": "3"},
                    {"attrname": "Host_Writes_32MiB", "rawvalue": "456"},
                    {"attrname": "Host_Reads_32MiB", "rawvalue": "789"},
                    {"attrname": "Total_LBAs_Written", "rawvalue": "78156288000", "value": 99},
                ]
            }
        return {"data": []}

    coordinator.api.async_call = AsyncMock(side_effect=async_call)
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "hotpluggable": False,
        }
    ]

    _, attributes_by_canonical, _ = await coordinator._async_fetch_smart(disks)

    attributes = attributes_by_canonical["/dev/sda"]
    assert attributes["Wear_Leveling_Count"] == "1200"
    assert attributes["Wear_Leveling_Count__value"] == 97
    assert attributes["Power_On_Hours"] == "1234"
    assert attributes["Power_Cycle_Count"] == "10"
    assert attributes["Current_Pending_Sector"] == "1"
    assert attributes["Offline_Uncorrectable"] == "0"
    assert attributes["Reported_Uncorrect"] == "0"
    assert attributes["CRC_Error_Count"] == "2"
    assert attributes["Unsafe_Shutdown_Count"] == "3"
    assert attributes["Host_Writes_32MiB"] == "456"
    assert attributes["Host_Reads_32MiB"] == "789"
    # Total_LBAs_* is not a wear attribute — no value column kept.
    assert "Total_LBAs_Written__value" not in attributes


@pytest.mark.asyncio
async def test_smart_fetch_normalizes_crc_attribute_by_numeric_id(hass, config_entry) -> None:
    """Vendor-named CRC attribute 199 maps to UDMA_CRC_Error_Count (Issue #167).

    SanDisk SSDs report SMART attribute 199 as ``SATA_CRC_Error`` instead of
    ``UDMA_CRC_Error_Count``. OMV exposes the standardized numeric ID, so the
    attribute must be normalized to the canonical key and the CRC binary sensor
    must become available instead of unavailable.
    """
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)

    async def async_call(service, method, params=None, **kwargs):
        if method == "getAttributes":
            return {
                "data": [
                    {"id": 199, "attrname": "SATA_CRC_Error", "rawvalue": "0"},
                ]
            }
        return {"data": []}

    coordinator.api.async_call = AsyncMock(side_effect=async_call)
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "hotpluggable": False,
        }
    ]

    _, attributes_by_canonical, _ = await coordinator._async_fetch_smart(disks)

    attributes = attributes_by_canonical["/dev/sda"]
    assert attributes["UDMA_CRC_Error_Count"] == "0"
    # The vendor-specific raw name is not kept as a separate key.
    assert "SATA_CRC_Error" not in attributes


@pytest.mark.asyncio
async def test_smart_fetch_crc_attribute_absent_stays_missing(hass, config_entry) -> None:
    """A drive without SMART attribute 199 keeps the CRC key absent (Issue #167).

    The CRC binary sensor must remain unavailable rather than reporting a
    false zero when the attribute is genuinely missing.
    """
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)

    async def async_call(service, method, params=None, **kwargs):
        if method == "getAttributes":
            return {
                "data": [
                    {"id": 5, "attrname": "Reallocated_Sector_Ct", "rawvalue": "0"},
                    {"id": 190, "attrname": "Airflow_Temperature_Cel", "rawvalue": "32"},
                ]
            }
        return {"data": []}

    coordinator.api.async_call = AsyncMock(side_effect=async_call)
    disks = [
        {
            "disk_key": "sda",
            "devicename": "sda",
            "canonicaldevicefile": "/dev/sda",
            "hotpluggable": False,
        }
    ]

    _, attributes_by_canonical, _ = await coordinator._async_fetch_smart(disks)

    attributes = attributes_by_canonical["/dev/sda"]
    assert "UDMA_CRC_Error_Count" not in attributes
    assert attributes["Reallocated_Sector_Ct"] == "0"


@pytest.mark.asyncio
async def test_apply_smart_derives_nvme_wear_and_data_volumes(hass, config_entry) -> None:
    """NVMe health values map to wear_percent and data_written/read_tb (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)
    disk = {
        "disk_key": "nvme0n1",
        "devicename": "nvme0n1",
        "canonicaldevicefile": "/dev/nvme0n1",
    }
    nvme_health = OMVDataUpdateCoordinator._parse_nvme_health(_NVME_SMARTCTL_OUTPUT)

    coordinator._apply_smart_to_disks([disk], [], {}, {"/dev/nvme0n1": nvme_health})

    assert disk["wear_percent"] == 98.0
    # Data units are 512 000-byte blocks: 1 892 791 876 units ≈ 969.11 TB.
    assert disk["data_written_tb"] == pytest.approx(969.11, abs=0.01)
    assert disk["data_read_tb"] == pytest.approx(299.87, abs=0.01)
    assert disk["nvme_health"]["unsafe_shutdowns"] == 26


@pytest.mark.asyncio
async def test_apply_smart_derives_sata_ssd_wear_from_value_column(hass, config_entry) -> None:
    """SATA SSD wear derives from 100 - normalized value; LBAs convert at 512 B (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)
    disk = {
        "disk_key": "sda",
        "devicename": "sda",
        "canonicaldevicefile": "/dev/sda",
    }
    attributes = {
        "Wear_Leveling_Count": "1200",
        "Wear_Leveling_Count__value": 97,
        "Total_LBAs_Written": "78156288000",
        "Total_LBAs_Read": "39078144000",
    }

    coordinator._apply_smart_to_disks([disk], [], {"/dev/sda": attributes}, {})

    assert disk["wear_percent"] == 3.0
    assert disk["data_written_tb"] == pytest.approx(40.02, abs=0.01)
    assert disk["data_read_tb"] == pytest.approx(20.01, abs=0.01)


@pytest.mark.asyncio
async def test_apply_smart_derives_percent_lifetime_remain_raw_as_used(hass, config_entry) -> None:
    """Micron's Percent_Lifetime_Remain raw value counts percentage used (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)
    disk = {
        "disk_key": "sda",
        "devicename": "sda",
        "canonicaldevicefile": "/dev/sda",
    }

    coordinator._apply_smart_to_disks([disk], [], {"/dev/sda": {"Percent_Lifetime_Remain": "12"}}, {})

    assert disk["wear_percent"] == 12.0


@pytest.mark.asyncio
async def test_apply_smart_leaves_hdds_without_wear_fields(hass, config_entry) -> None:
    """HDDs (no wear attributes, 'unknown' placeholders) get no wear/data fields (#54)."""
    config_entry.add_to_hass(hass)
    coordinator = _make_smart_coordinator(hass, config_entry)
    disk = {
        "disk_key": "sda",
        "devicename": "sda",
        "canonicaldevicefile": "/dev/sda",
        "Wear_Leveling_Count": "unknown",
        "Percent_Lifetime_Remain": "unknown",
        "Total_LBAs_Written": "unknown",
        "Total_LBAs_Read": "unknown",
    }

    coordinator._apply_smart_to_disks([disk], [], {"/dev/sda": {"Raw_Read_Error_Rate": "0"}}, {})

    assert "wear_percent" not in disk
    assert "data_written_tb" not in disk
    assert "data_read_tb" not in disk
    assert "nvme_health" not in disk


@pytest.mark.asyncio
async def test_smart_interval_caches_nvme_health_between_polls(hass, config_entry) -> None:
    """Cached NVMe health is re-applied to fresh disks within the SMART interval (#54)."""
    patched_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={CONF_SMART_INTERVAL: 3600},
    )
    patched_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        if method == "getExtendedInformation":
            return _NVME_SMARTCTL_OUTPUT
        return {"data": []}

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, patched_entry, api, scan_interval=60)
    coordinator.omv_version = 8

    def make_disks() -> list[dict]:
        return [
            {
                "disk_key": "nvme0n1",
                "devicename": "nvme0n1",
                "canonicaldevicefile": "/dev/nvme0n1",
                "hotpluggable": False,
                "overallstatus": "unknown",
            }
        ]

    disks1 = make_disks()
    await coordinator._async_collect_smart(disks1)
    assert disks1[0]["wear_percent"] == 98.0

    api.async_call.reset_mock()

    disks2 = make_disks()
    await coordinator._async_collect_smart(disks2)
    assert not any(call.args[0] == "Smart" for call in api.async_call.await_args_list)
    assert disks2[0]["wear_percent"] == 98.0
    assert disks2[0]["data_written_tb"] == pytest.approx(969.11, abs=0.01)


@pytest.mark.asyncio
async def test_normalize_hwinfo_uses_api_memused_field(hass, config_entry) -> None:
    """memUsed must use the API's memUsed field (= total - available), not total - free.

    On systems with aggressive kernel caching (e.g. Raspberry Pi), memFree is
    tiny while memAvailable is large. Using total-free would give ~93% instead
    of the correct ~28% that the OMV GUI itself shows.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    # memFree is tiny (lots of kernel cache), but memUsed (= total - available) is small
    result = coordinator._normalize_hwinfo(
        {
            "hostname": "nas",
            "version": "8.1.2-1",
            "cpuUtilization": 10.0,
            "memTotal": 16000,
            "memFree": 500,  # tiny free → total-free would be 96.9%
            "memUsed": 4480,  # API's memUsed = total - available (= 28%)
            "uptime": 0,
            "availablePkgUpdates": 0,
        }
    )
    # Must use API's memUsed (4480), not total-free (15500)
    assert result["memUsed"] == 4480
    assert result["memUsage"] == 28.0


@pytest.mark.asyncio
async def test_normalize_hwinfo_falls_back_to_calculated_memusage(hass, config_entry) -> None:
    """memUsage must fall back to memUsed/memTotal when memUtilization is absent."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    result = coordinator._normalize_hwinfo(
        {
            "hostname": "nas",
            "version": "7.0.0-1",
            "cpuUtilization": 5.0,
            "memTotal": 8000,
            "memUsed": 2000,
            # memUtilization intentionally absent
            "uptime": 0,
            "availablePkgUpdates": 0,
        }
    )
    # 2000/8000 * 100 = 25.0
    assert result["memUsage"] == 25.0


@pytest.mark.asyncio
async def test_normalize_disks_stores_hotpluggable_flag(hass, config_entry) -> None:
    """_normalize_disks must store the hotpluggable flag from the API response."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sda",
                "canonicaldevicefile": "/dev/sda",
                "devicefile": "/dev/sda",
                "hotpluggable": True,
            },
            {
                "devicename": "sdb",
                "canonicaldevicefile": "/dev/sdb",
                "devicefile": "/dev/sdb",
                "hotpluggable": False,
            },
        ]
    )

    assert disks[0]["hotpluggable"] is True
    assert disks[1]["hotpluggable"] is False


@pytest.mark.asyncio
async def test_virtual_filesystems_skip_size_based_disk_mapping(hass, config_entry) -> None:
    """Virtual/pooling filesystems must not be matched to a disk via size fallback."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(
        hass,
        config_entry,
        api,
        scan_interval=60,
    )

    disks = [
        {
            "disk_key": "sdb",
            "devicename": "sdb",
            "devicefile": "/dev/sdb",
            "canonicaldevicefile": "/dev/sdb",
            "total_size_gb": 119.2,
        },
    ]

    filesystems = coordinator._normalize_filesystems(
        [
            {
                "uuid": "f6ec31b6-a888-4ba8-84dc-b40e73fbfcc7",
                "type": "fuse.mergerfs",
                "label": "mergerfs_test",
                "devicename": "/srv/mergerfs/mergerfs_test",
                "devicefile": "/srv/mergerfs/mergerfs_test",
                "canonicaldevicefile": "/srv/mergerfs/mergerfs_test",
                "parentdevicefile": False,
                "mounted": True,
                "mountpoint": "/srv/mergerfs/mergerfs_test",
                "available": 117 * 1000000000,
                "size": 117 * 1000000000,
                "percentage": 1,
            },
            {
                "uuid": "nfs-uuid-789",
                "type": "nfs4",
                "label": "nas-share",
                "devicename": "192.168.1.100:/share",
                "devicefile": "192.168.1.100:/share",
                "canonicaldevicefile": "192.168.1.100:/share",
                "parentdevicefile": False,
                "mounted": True,
                "mountpoint": "/srv/nfs",
                "available": 100 * 1000000000,
                "size": 119 * 1000000000,
                "percentage": 16,
            },
        ],
        disks,
    )

    assert filesystems[0]["disk_key"] is None, "mergerfs must not map to a disk via size"
    assert filesystems[1]["disk_key"] is None, "nfs must not map to a disk via size"


@pytest.mark.asyncio
async def test_normalize_disks_strips_dev_prefix_from_devicename(hass, config_entry) -> None:
    """_normalize_disks must normalize devicename by stripping /dev/ prefix.

    OMV 8 may return devicename as '/dev/md0' instead of 'md0'. Without
    normalization, _augment_disks_with_logical_storage would later add a
    second synthetic 'md0' entry (since 'md0' != '/dev/md0'), producing
    duplicate sensors for every md RAID array (Issue #27).
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "/dev/md0",
                "canonicaldevicefile": "/dev/md0",
                "devicefile": "/dev/md0",
                "israid": True,
                "description": "RAID 1 (md0)",
            },
        ]
    )

    assert len(disks) == 1
    assert disks[0]["disk_key"] == "md0", "disk_key must not contain /dev/ prefix"
    assert disks[0]["devicename"] == "md0", "devicename must not contain /dev/ prefix"


@pytest.mark.asyncio
async def test_augment_disks_does_not_add_duplicate_when_dev_prefix_present(hass, config_entry) -> None:
    """_augment_disks_with_logical_storage must not add a synthetic entry when
    the disk list already contains the md device (even if its disk_key has
    the /dev/ prefix from an older normalization path).

    Regression test for Issue #27: duplicate disk sensors for md RAID arrays.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    # Simulate a disk list that has the md device with /dev/ prefix still present
    # (guards against regressions if a future code path re-introduces unnormalized keys)
    existing_disks = [
        {
            "disk_key": "/dev/md0",
            "devicename": "/dev/md0",
            "canonicaldevicefile": "/dev/md0",
            "devicefile": "/dev/md0",
            "israid": True,
            "is_logical": False,
        }
    ]

    # Filesystem record that points to md0 via canonicaldevicefile
    filesystem_response = [
        {
            "uuid": "fs-uuid-1",
            "devicename": "md0",
            "devicefile": "/dev/md0",
            "canonicaldevicefile": "/dev/md0",
            "parentdevicefile": "/dev/md0",
            "type": "ext4",
            "size": "2000000000",
        }
    ]

    result = coordinator._augment_disks_with_logical_storage(existing_disks, filesystem_response)

    md_entries = [d for d in result if "md0" in str(d.get("disk_key", ""))]
    assert len(md_entries) == 1, (
        f"Expected 1 md0 disk entry, got {len(md_entries)}: {[d['disk_key'] for d in md_entries]}"
    )


@pytest.mark.asyncio
async def test_tempmon_sensors_normalized(hass, config_entry) -> None:
    """Test that TempMon.getSensorsList records are normalized into coordinator data."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {
                "data": [
                    {
                        "uuid": "uuid-1",
                        "name": "CPU Temp",
                        "scriptpath": "/usr/local/bin/cpu-temp",
                        "divisor": 1000,
                        "widgetgroup": "CPU",
                        "currenttemp": "26.8 °C",
                    },
                    {
                        "uuid": "uuid-2",
                        "name": "NVMe Temp",
                        "scriptpath": "/usr/local/bin/nvme-temp",
                        "divisor": 1,
                        "widgetgroup": "",
                        "currenttemp": "38.0 °C",
                    },
                ],
                "total": 2,
            },
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    sensors = data["tempmon"]
    assert len(sensors) == 2

    cpu = next(s for s in sensors if s["name"] == "CPU Temp")
    assert cpu["sensor_key"] == "uuid-1"
    assert cpu["temperature"] == 26.8
    assert cpu["widgetgroup"] == "CPU"

    nvme = next(s for s in sensors if s["name"] == "NVMe Temp")
    assert nvme["sensor_key"] == "uuid-2"
    assert nvme["temperature"] == 38.0
    assert nvme["widgetgroup"] == ""


@pytest.mark.asyncio
async def test_tempmon_absent_when_plugin_not_installed(hass, config_entry) -> None:
    """Test that coordinator.data['tempmon'] is empty when the plugin is not installed."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("TempMon", "getSensorsList"):
            raise OMVApiError("RPC service TempMon not found")
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["tempmon"] == []


@pytest.mark.asyncio
async def test_tempmon_script_error_returns_none_temperature(hass, config_entry) -> None:
    """Test that a sensor with a failing script (currenttemp='-') gets temperature=None."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": []},
            ("TempMon", "getSensorsList"): {
                "data": [
                    {
                        "uuid": "uuid-1",
                        "name": "Broken Sensor",
                        "scriptpath": "/usr/local/bin/broken",
                        "divisor": 1,
                        "widgetgroup": "",
                        "currenttemp": "-",
                    }
                ],
                "total": 1,
            },
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert len(data["tempmon"]) == 1
    assert data["tempmon"][0]["temperature"] is None


@pytest.mark.asyncio
async def test_kvm_vms_normalized(hass, config_entry) -> None:
    """Test that Kvm.getVmList records are normalized into coordinator data."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {
                "data": [
                    {
                        "uuid": "vm-uuid-1",
                        "name": "homeassistant",
                        "state": "Running",
                        "autostart": 1,
                        "memory": "2048",
                        "vcpu": "2",
                    },
                    {
                        "uuid": "",
                        "name": "scratch-vm",
                        "state": "Shut off",
                        "autostart": 0,
                    },
                ],
                "total": 2,
            },
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    vms = data["kvm"]
    assert len(vms) == 2

    running = next(vm for vm in vms if vm["vm_key"] == "vm-uuid-1")
    assert running["uuid"] == "vm-uuid-1"
    assert running["name"] == "homeassistant"
    assert running["state"] == "running"
    assert running["running"] is True
    assert running["autostart"] is True
    assert running["memory"] == 2048.0
    assert running["vcpu"] == 2.0

    stopped = next(vm for vm in vms if vm["vm_key"] == "scratch-vm")
    assert stopped["uuid"] == ""
    assert stopped["state"] == "shut_off"
    assert stopped["running"] is False
    assert stopped["autostart"] is False
    assert "memory" not in stopped
    assert "vcpu" not in stopped


@pytest.mark.asyncio
async def test_kvm_absent_when_plugin_not_installed(hass, config_entry) -> None:
    """Test that coordinator.data['kvm'] is empty when the KVM plugin is not installed."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"

    async def async_call(service, method, params=None, **kwargs):
        if (service, method) == ("Kvm", "getVmList"):
            raise OMVApiError("RPC service Kvm not found")
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): [],
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("zfs", "listDatasets"): [],
            ("zfs", "getAllSnapshots"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["kvm"] == []


def test_build_inventory_includes_vms() -> None:
    """Test that build_inventory exposes normalized VMs for the options flow."""
    inventory = OMVDataUpdateCoordinator.build_inventory(
        {
            "kvm": [
                {"vm_key": "vm-uuid-1", "name": "homeassistant"},
                {"vm_key": "vm-uuid-2", "name": "scratch-vm"},
            ],
        }
    )

    assert [item["value"] for item in inventory[CONF_SELECTED_VMS]] == ["vm-uuid-1", "vm-uuid-2"]
    assert [item["label"] for item in inventory[CONF_SELECTED_VMS]] == ["homeassistant", "scratch-vm"]


def test_build_inventory_excludes_zfs_filesystems() -> None:
    """ZFS filesystems are not offered in the filesystem selection.

    ZFS mounts are represented by pool/dataset entities (Issue #113), not by
    filesystem sensors, so offering them in the filesystem selection would let
    the user pick a filesystem that silently produces no entity.
    """
    inventory = OMVDataUpdateCoordinator.build_inventory(
        {
            "fs": [
                {"uuid": "fs-ext4", "label": "data", "type": "ext4", "mountdir": "/data"},
                {"uuid": "fs-zfs", "label": "bigdata", "type": "zfs", "mountdir": "/bigdata"},
            ],
        }
    )

    values = {item["value"] for item in inventory[CONF_SELECTED_FILESYSTEMS]}
    assert "fs-ext4" in values
    assert "fs-zfs" not in values


@pytest.mark.asyncio
async def test_filter_data_by_selection_filters_vms(hass, config_entry) -> None:
    """Test that filter_data_by_selection honors CONF_SELECTED_VMS."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()

    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    data = {
        "hwinfo": {},
        "disk": [],
        "fs": [],
        "service": [],
        "network": [],
        "raid": [],
        "zfs": [],
        "smart": [],
        "compose": [],
        "compose_projects": [],
        "compose_volumes": [],
        "kvm": [
            {"vm_key": "vm-uuid-1", "name": "homeassistant"},
            {"vm_key": "vm-uuid-2", "name": "scratch-vm"},
        ],
    }

    filtered = coordinator.filter_data_by_selection(data, {CONF_SELECTED_VMS: ["vm-uuid-1"]})

    assert [vm["vm_key"] for vm in filtered["kvm"]] == ["vm-uuid-1"]


@pytest.mark.asyncio
async def test_normalize_kvm_handles_real_plugin_payload(hass, config_entry) -> None:
    """The real openmediavault-kvm payload (vmname/mem/cpu) must normalize."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    vms = coordinator._normalize_kvm(
        [
            {
                "vmname": "homeassistant",
                "virttype": "vm",
                "mem": 2147483648,
                "cpu": 2,
                "state": "shut off",
                "autostart": True,
                "vncport": "n/a",
                "spiceport": "5901",
                "arch": "x86_64",
            }
        ]
    )

    assert len(vms) == 1
    vm = vms[0]
    assert vm["vm_key"] == "homeassistant"
    assert vm["name"] == "homeassistant"
    assert vm["state"] == "shut_off"
    assert vm["running"] is False
    assert vm["autostart"] is True
    assert vm["virttype"] == "vm"
    assert vm["vncport"] == "n/a"
    assert vm["spiceport"] == "5901"
    assert vm["memory"] == 2048
    assert vm["vcpu"] == 2.0


@pytest.mark.asyncio
async def test_normalize_kvm_handles_legacy_payload(hass, config_entry) -> None:
    """Legacy-shaped records (uuid/name/memory/vcpu) keep normalizing."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    vms = coordinator._normalize_kvm(
        [
            {
                "uuid": "vm-uuid-1234",
                "name": "homeassistant",
                "state": "running",
                "autostart": False,
                "memory": 2048.0,
                "vcpu": 2.0,
            }
        ]
    )

    assert len(vms) == 1
    vm = vms[0]
    assert vm["vm_key"] == "vm-uuid-1234"
    assert vm["name"] == "homeassistant"
    assert vm["running"] is True
    assert vm["virttype"] == "vm"
    assert vm["vncport"] == "n/a"
    assert vm["memory"] == 2048.0
    assert vm["vcpu"] == 2.0


@pytest.mark.asyncio
async def test_normalize_kvm_skips_records_without_any_name(hass, config_entry) -> None:
    """Records lacking vmname, uuid and name are dropped."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    assert coordinator._normalize_kvm([{"state": "running"}]) == []


@pytest.mark.asyncio
async def test_async_execute_vm_command_calls_kvm_do_command(hass, config_entry) -> None:
    """The VM command helper must send the exact Kvm.doCommand param dict."""
    api = Mock()
    api.async_call = AsyncMock(return_value=None)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    vm = {
        "vm_key": "homeassistant",
        "name": "homeassistant",
        "virttype": "vm",
        "vncport": "n/a",
        "spiceport": "5901",
    }
    await coordinator.async_execute_vm_command(vm, "poweron")

    api.async_call.assert_awaited_once_with(
        "Kvm",
        "doCommand",
        {
            "command": "poweron",
            "name": "homeassistant",
            "virttype": "vm",
            "vncport": "n/a",
            "spiceport": "5901",
            "hostport": "n/a",
            "hostport2": "n/a",
        },
    )


@pytest.mark.asyncio
async def test_normalize_nut_parses_upsc_output(hass, config_entry) -> None:
    """Raw upsc output must yield charge, runtime, load and online status."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    nut = coordinator._normalize_nut(
        "battery.charge: 100\nbattery.runtime: 1320\ndevice.model: Eaton 5E\nups.load: 23\nups.status: OL\n"
    )

    assert nut["battery_charge"] == 100.0
    assert nut["battery_runtime"] == 1320.0
    assert nut["load"] == 23.0
    assert nut["status"] == "OL"
    assert nut["on_battery"] is False
    assert nut["model"] == "Eaton 5E"
    assert nut["raw"]["ups.status"] == "OL"


@pytest.mark.asyncio
async def test_normalize_nut_detects_on_battery(hass, config_entry) -> None:
    """An 'OB DISCHRG' ups.status must flag on_battery."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    nut = coordinator._normalize_nut("battery.charge: 87\nups.status: OB DISCHRG\nups.load: 31\n")

    assert nut["on_battery"] is True
    assert nut["status"] == "OB DISCHRG"
    assert nut["battery_charge"] == 87.0


@pytest.mark.asyncio
async def test_normalize_nut_treats_disabled_and_missing_as_empty(hass, config_entry) -> None:
    """Localized 'Service disabled' strings and absent RPCs yield an empty dict."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    assert coordinator._normalize_nut("Service disabled") == {}
    assert coordinator._normalize_nut("Dienst deaktiviert") == {}
    assert coordinator._normalize_nut([]) == {}
    assert coordinator._normalize_nut(None) == {}


@pytest.mark.asyncio
async def test_filter_data_passes_nut_through(hass, config_entry) -> None:
    """filter_data_by_selection must pass the nut dict through unchanged."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    nut = {"battery_charge": 100.0, "status": "OL", "on_battery": False}
    filtered = coordinator.filter_data_by_selection({"nut": nut}, {})

    assert filtered["nut"] == nut


@pytest.mark.asyncio
async def test_normalize_rsync_builds_records_with_name_fallbacks(hass, config_entry) -> None:
    """Rsync records must carry a stable key, name fallbacks and a schedule string."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    jobs = coordinator._normalize_rsync(
        [
            {
                "uuid": "uuid-with-comment",
                "enable": True,
                "comment": "Backup media",
                "type": "local",
                "mode": "push",
                "srcname": "/srv/media",
                "destname": "/srv/backup",
                "minute": "0",
                "hour": "3",
                "dayofmonth": "*",
                "month": "*",
                "dayofweek": "*",
            },
            {
                "uuid": "uuid-no-comment",
                "enable": False,
                "comment": "",
                "type": "remote",
                "mode": "pull",
                "srcname": "host:/data",
                "destname": "/srv/mirror",
                "minute": "30",
                "hour": "4",
                "dayofmonth": "*",
                "month": "*",
                "dayofweek": "0",
            },
            {"uuid": "", "comment": "no uuid -> dropped"},
        ]
    )

    assert len(jobs) == 2
    assert jobs[0]["rsync_key"] == "uuid-with-comment"
    assert jobs[0]["name"] == "Backup media"
    assert jobs[0]["enabled"] is True
    assert jobs[0]["schedule"] == "0 3 * * *"
    assert jobs[1]["name"] == "host:/data → /srv/mirror"
    assert jobs[1]["enabled"] is False
    assert jobs[1]["mode"] == "pull"
    assert jobs[1]["schedule"] == "30 4 * * 0"


@pytest.mark.asyncio
async def test_normalize_rsync_handles_absent_rpc(hass, config_entry) -> None:
    """An absent Rsync RPC ([] response) must yield an empty job list."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    assert coordinator._normalize_rsync([]) == []
    assert coordinator._normalize_rsync(None) == []


@pytest.mark.asyncio
async def test_async_execute_rsync_job_calls_rsync_execute(hass, config_entry) -> None:
    """The rsync job helper must call Rsync.execute with the job uuid."""
    api = Mock()
    api.async_call = AsyncMock(return_value="/tmp/bgstatusXYZ")
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    result = await coordinator.async_execute_rsync_job("rsync-uuid-0001")

    api.async_call.assert_awaited_once_with("Rsync", "execute", {"uuid": "rsync-uuid-0001"})
    assert result == "/tmp/bgstatusXYZ"


@pytest.mark.asyncio
async def test_filter_data_passes_rsync_through(hass, config_entry) -> None:
    """filter_data_by_selection must pass rsync jobs through unfiltered."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    jobs = [{"rsync_key": "rsync-uuid-0001", "name": "Backup media", "enabled": True}]
    filtered = coordinator.filter_data_by_selection({"rsync": jobs}, {})

    assert filtered["rsync"] == jobs


@pytest.mark.asyncio
async def test_normalize_cron_builds_records_with_name_fallbacks(hass, config_entry) -> None:
    """Cron records must carry a stable key, name fallbacks and a schedule string."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    long_command = "/usr/local/bin/very-long-maintenance-script.sh --all"
    jobs = coordinator._normalize_cron(
        [
            {
                "uuid": "uuid-with-comment",
                "enable": True,
                "comment": "Nightly cleanup",
                "command": "/usr/local/bin/cleanup.sh",
                "username": "root",
                "minute": "0",
                "hour": "2",
                "dayofmonth": "*",
                "month": "*",
                "dayofweek": "*",
            },
            {
                "uuid": "uuid-long-command",
                "enable": False,
                "comment": "",
                "command": long_command,
                "username": "root",
                "minute": "15",
                "hour": "5",
                "dayofmonth": "*",
                "month": "*",
                "dayofweek": "6",
            },
            {
                "uuid": "uuid-no-comment-no-command",
                "enable": True,
                "comment": "",
                "command": "",
            },
            {"uuid": "", "comment": "no uuid -> dropped"},
        ]
    )

    assert len(jobs) == 3
    assert jobs[0]["cron_key"] == "uuid-with-comment"
    assert jobs[0]["name"] == "Nightly cleanup"
    assert jobs[0]["enabled"] is True
    assert jobs[0]["command"] == "/usr/local/bin/cleanup.sh"
    assert jobs[0]["username"] == "root"
    assert jobs[0]["schedule"] == "0 2 * * *"
    assert jobs[1]["name"] == f"{long_command[:37]}..."
    assert jobs[1]["enabled"] is False
    assert jobs[1]["schedule"] == "15 5 * * 6"
    assert jobs[2]["name"] == "uuid-no-comment-no-command"
    assert jobs[2]["schedule"] == "* * * * *"


@pytest.mark.asyncio
async def test_normalize_cron_handles_absent_rpc(hass, config_entry) -> None:
    """An absent Cron RPC ([] response) must yield an empty job list."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    assert coordinator._normalize_cron([]) == []
    assert coordinator._normalize_cron(None) == []


@pytest.mark.asyncio
async def test_async_execute_cron_job_calls_cron_execute(hass, config_entry) -> None:
    """The cron job helper must call Cron.execute with the job uuid."""
    api = Mock()
    api.async_call = AsyncMock(return_value="/tmp/bgstatusCRON")
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    result = await coordinator.async_execute_cron_job("cron-uuid-0001")

    api.async_call.assert_awaited_once_with("Cron", "execute", {"uuid": "cron-uuid-0001"})
    assert result == "/tmp/bgstatusCRON"


@pytest.mark.asyncio
async def test_filter_data_passes_cron_through(hass, config_entry) -> None:
    """filter_data_by_selection must pass cron jobs through unfiltered.

    The cron selection is an opt-in for button creation, not a data filter —
    even with other selections present, all jobs must survive.
    """
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    jobs = [
        {"cron_key": "cron-uuid-0001", "name": "Nightly cleanup", "enabled": True},
        {"cron_key": "cron-uuid-0002", "name": "Weekly task", "enabled": False},
    ]
    filtered = coordinator.filter_data_by_selection({"cron": jobs}, {"selected_cron_jobs": ["cron-uuid-0001"]})

    assert filtered["cron"] == jobs


@pytest.mark.asyncio
async def test_normalize_zfs_datasets_uses_path_keys_and_filters_types(hass, config_entry) -> None:
    """Dataset keys must be plain paths; non-Filesystem/Volume records are dropped."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    datasets = coordinator._normalize_zfs_datasets(
        [
            {
                "id": "root/pool-tank/poolfs-tank-media",
                "name": "media",
                "path": "tank/media",
                "type": "Filesystem",
                "used": str(420 * 1024**3),
                "available": str(580 * 1024**3),
                "mountpoint": "/srv/tank/media",
                "compression": "lz4",
                "encryption": "off",
            },
            {
                "id": "root/pool-tank/vol-tank-swap",
                "name": "swap",
                "path": "tank/swap",
                "type": "Volume",
                "used": str(8 * 1024**3),
                "available": str(580 * 1024**3),
                "mountpoint": "",
                "compression": "off",
                "encryption": "on",
            },
            {"id": "root/pool-tank", "name": "tank", "path": "tank", "type": "Pool"},
            {"id": "snap", "name": "s1", "path": "tank/media@s1", "type": "Snapshot"},
            {"name": "", "path": "", "type": "Filesystem"},
        ]
    )

    assert [d["dataset_key"] for d in datasets] == ["tank/media", "tank/swap"]
    assert datasets[0]["pool"] == "tank"
    assert datasets[0]["used_gb"] == pytest.approx(451.0, abs=1.0)
    assert datasets[0]["encrypted"] is False
    assert datasets[1]["type"] == "Volume"
    assert datasets[1]["encrypted"] is True
    assert datasets[1]["mountpoint"] == ""


@pytest.mark.asyncio
async def test_normalize_zfs_snapshots_aggregates_per_pool(hass, config_entry) -> None:
    """Snapshots aggregate to per-pool counts, including root-dataset snapshots."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    counts = coordinator._normalize_zfs_snapshots(
        [
            {"type": "Snapshot", "path": "tank/media@daily-1"},
            {"type": "Snapshot", "path": "tank/media@daily-2"},
            {"type": "Snapshot", "path": "tank@first"},
            {"type": "Snapshot", "path": "backup/docs@weekly"},
            {"type": "Filesystem", "path": "tank/media"},
            {"type": "Snapshot", "path": ""},
        ]
    )

    assert counts == {"tank": 3, "backup": 1}
    assert coordinator._normalize_zfs_snapshots([]) == {}


@pytest.mark.asyncio
async def test_async_scrub_zfs_pool_uses_plain_pool_name(hass, config_entry) -> None:
    """The scrub helper must call zfs.scrubPool with the plain pool name."""
    api = Mock()
    api.async_call = AsyncMock(return_value=None)
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    await coordinator.async_scrub_zfs_pool("tank")

    api.async_call.assert_awaited_once_with("zfs", "scrubPool", {"name": "tank"})


@pytest.mark.asyncio
async def test_filter_data_zfs_datasets_follow_pool_selection(hass, config_entry) -> None:
    """Datasets survive only when their owning pool survives the zfs filter."""
    api = Mock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    data = {
        "zfs": [{"name": "tank"}, {"name": "backup"}],
        "zfs_datasets": [
            {"dataset_key": "tank/media", "pool": "tank"},
            {"dataset_key": "backup/docs", "pool": "backup"},
        ],
    }

    filtered = coordinator.filter_data_by_selection(data, {"selected_zfs_pools": ["tank"]})
    assert [p["name"] for p in filtered["zfs"]] == ["tank"]
    assert [d["dataset_key"] for d in filtered["zfs_datasets"]] == ["tank/media"]

    unfiltered = coordinator.filter_data_by_selection(data, {})
    assert len(unfiltered["zfs_datasets"]) == 2


# --- Stable disk identity (Issue #144) -----------------------------------


@pytest.mark.asyncio
async def test_stable_disk_key_uses_by_id_link(hass, config_entry) -> None:
    """disk_key must prefer the /dev/disk/by-id link (stable, unique) over devicename.

    Regression test for Issue #144: /dev/sdX is volatile across reboots, but
    the by-id link (WWN or serial+port) is stable and unique.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "01UL1B3",
                "model": "WD2000FYYZ",
                "devicelinks": [
                    "/dev/disk/by-id/ata-WDC_WD2000FYYZ-01UL1B3",
                    "/dev/disk/by-path/platform-0000:00:1f.2-usb-0:1:1.0-scsi-0:0:0:1",
                ],
            },
        ]
    )

    assert len(disks) == 1
    assert disks[0]["disk_key"] == "ata-WDC_WD2000FYYZ-01UL1B3", (
        "disk_key must be the by-id link suffix, not the volatile devicename"
    )
    assert disks[0]["devicename"] == "sdj", "devicename must remain the raw sdX name"


@pytest.mark.asyncio
async def test_stable_disk_key_falls_back_to_by_path(hass, config_entry) -> None:
    """disk_key must fall back to /dev/disk/by-path when no by-id link exists."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "01UL1B3",
                "devicelinks": [
                    "/dev/disk/by-path/platform-0000:00:1f.2-usb-0:1:1.0-scsi-0:0:0:1",
                ],
            },
        ]
    )

    assert len(disks) == 1
    assert disks[0]["disk_key"] == "platform-0000:00:1f.2-usb-0:1:1.0-scsi-0:0:0:1"


@pytest.mark.asyncio
async def test_stable_disk_key_falls_back_to_serialnumber_when_no_links(hass, config_entry) -> None:
    """disk_key must fall back to the hardware serial when no links exist.

    Owner design decision on Issue #144 (2026-11-01): mirror the Proxmox
    integration's chain by-id -> by-path -> serialnumber -> devicename, so a
    disk without udev links still keeps a stable identity across reboots.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "01UL1B3",
            },
        ]
    )

    assert len(disks) == 1
    assert disks[0]["disk_key"] == "01UL1B3", "no links -> the hardware serial is more stable than the devicename"
    assert disks[0]["devicename"] == "sdj", "devicename must remain the raw sdX name"


@pytest.mark.asyncio
async def test_stable_disk_key_serial_collision_falls_back_to_devicename(hass, config_entry) -> None:
    """Two disks without links sharing one serial must not collide; the second
    falls back to its devicename so both remain distinct."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "DUP01",
            },
            {
                "devicename": "sdk",
                "canonicaldevicefile": "/dev/sdk",
                "devicefile": "/dev/sdk",
                "serialnumber": "DUP01",
            },
        ]
    )

    assert len(disks) == 2, "two physical disks must stay two distinct records"
    keys = {d["disk_key"] for d in disks}
    assert len(keys) == 2, f"duplicate serial must not collide; got {keys}"
    assert "DUP01" in keys
    assert "sdk" in keys, "colliding disk must fall back to its devicename"


@pytest.mark.asyncio
async def test_stable_disk_key_falls_back_to_devicename_when_no_links(hass, config_entry) -> None:
    """disk_key must keep the devicename when no links AND no serial exist."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "",
            },
        ]
    )

    assert len(disks) == 1
    assert disks[0]["disk_key"] == "sdj", "no links and no serial -> devicename is the last resort"


@pytest.mark.asyncio
async def test_stable_disk_key_collision_falls_back_to_devicename(hass, config_entry) -> None:
    """A duplicate by-id (USB controller shares one serial) must not collide.
    The second disk falls through to its serial (still stable, still distinct);
    a third disk whose serial is ALSO claimed ends at its devicename."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    disks = coordinator._normalize_disks(
        [
            {
                "devicename": "sdj",
                "canonicaldevicefile": "/dev/sdj",
                "devicefile": "/dev/sdj",
                "serialnumber": "DUP01",
                "devicelinks": ["/dev/disk/by-id/usb-CTRL_DUP01-0:0"],
            },
            {
                "devicename": "sdk",
                "canonicaldevicefile": "/dev/sdk",
                "devicefile": "/dev/sdk",
                "serialnumber": "DUP01",
                "devicelinks": ["/dev/disk/by-id/usb-CTRL_DUP01-0:0"],
            },
            {
                "devicename": "sdl",
                "canonicaldevicefile": "/dev/sdl",
                "devicefile": "/dev/sdl",
                "serialnumber": "DUP01",
                "devicelinks": ["/dev/disk/by-id/usb-CTRL_DUP01-0:0"],
            },
        ]
    )

    assert len(disks) == 3, "three physical disks must stay three distinct records"
    keys = {d["disk_key"] for d in disks}
    assert len(keys) == 3, f"duplicate by-id must not collide; got {keys}"
    assert "usb-CTRL_DUP01-0:0" in keys
    assert "DUP01" in keys, "by-id collision falls through to the serial"
    assert "sdl" in keys, "by-id AND serial collision ends at the devicename"


@pytest.mark.asyncio
async def test_filter_selection_matches_legacy_devicename_after_stable_key_change(hass, config_entry) -> None:
    """Selections saved before 2.10.0 hold /dev/sdX names (Issue #144 follow-up).

    disk_key is now the stable by-id link, so the selection filter must also
    match the devicename. Otherwise every previously selected physical disk
    disappears from the filtered data and the stale-cleanup pass deletes its
    entities and device (lost RAID-member temperature/SMART sensors).
    """
    config_entry = config_entry.__class__(
        domain=config_entry.domain,
        title=config_entry.title,
        data=config_entry.data,
        options={
            CONF_SELECTED_DISKS: ["sda", "sdb"],
            CONF_SELECTED_RAIDS: ["md0", "sdd"],
        },
    )
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.168.1.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    data = {
        "hwinfo": {},
        "disk": [
            {"disk_key": "ata-Seagate_ST4000VN008_Z123", "devicename": "sda"},
            {"disk_key": "ata-WDC_WD101EDBZ-11B1DA0_WD-ABC", "devicename": "sdb"},
            {"disk_key": "ata-WDC_WD101EDBZ-11B1DA0_WD-DEF", "devicename": "sdc"},
            {"disk_key": "md0", "devicename": "md0", "israid": True, "is_logical": True},
            {"disk_key": "ata-RAID_MEMBER_X", "devicename": "sdd", "israid": True},
        ],
        "fs": [],
        "service": [],
        "network": [],
        "raid": [],
        "zfs": [],
        "smart": [],
        "compose": [],
        "compose_projects": [],
        "compose_volumes": [],
        "kvm": [],
        "gpu": {},
    }

    filtered = coordinator.filter_data_by_selection(data, config_entry.options)
    assert [disk["devicename"] for disk in filtered["disk"]] == ["sda", "sdb", "md0", "sdd"], (
        "legacy devicename selections must keep matching after the stable-key change"
    )

    # New-style selections by the stable disk_key keep working too. Without a
    # raid selection, RAID devices pass unfiltered (empty_means_all).
    filtered_new = coordinator.filter_data_by_selection(
        data, {CONF_SELECTED_DISKS: ["ata-WDC_WD101EDBZ-11B1DA0_WD-DEF"]}
    )
    assert [disk["devicename"] for disk in filtered_new["disk"]] == ["sdc", "md0", "sdd"]


@pytest.mark.asyncio
async def test_smart_queries_hotpluggable_internal_sata_disk(hass, config_entry) -> None:
    """Hotplug-capable SATA ports (e.g. Odroid HC4) must not exclude internal
    ATA disks from SMART attributes (Issue #144 follow-up). Only USB devices
    are pre-skipped; a hotpluggable disk with an ata- by-id key is queried.
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)
    disks = [
        {
            "disk_key": "ata-WDC_WD101EDBZ-11B1DA0_WD-ABC",
            "devicename": "sdb",
            "canonicaldevicefile": "/dev/sdb",
            "devicefile": "/dev/sdb",
            "hotpluggable": True,
            "overallstatus": "unknown",
        }
    ]

    async def async_call(service, method, params=None, **kwargs):
        if method in ("getListBg", "getList"):
            return {"data": [{"devicename": "sdb", "temperature": 35, "overallstatus": "PASSED"}]}
        if method == "getAttributes":
            return {"data": [{"attrname": "Raw_Read_Error_Rate", "rawvalue": "0"}]}
        return []

    api.async_call = AsyncMock(side_effect=async_call)
    coordinator.omv_version = 8

    await coordinator._async_fetch_smart(disks)
    assert any(
        len(call.args) >= 2 and call.args[0] == "Smart" and call.args[1] == "getAttributes"
        for call in api.async_call.await_args_list
    ), "getAttributes was not called for a hotpluggable internal SATA disk"


@pytest.mark.asyncio
async def test_normalize_raids_does_not_list_array_as_own_member(hass, config_entry) -> None:
    """Without the openmediavault-md plugin the synthetic md0 record carries no
    member list; the array must not be recorded as its own member (Issue #144
    follow-up).
    """
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    coordinator = OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)

    raids = coordinator._normalize_raids(
        [
            {
                "disk_key": "md0",
                "devicename": "md0",
                "canonicaldevicefile": "/dev/md0",
                "description": "Logical storage device",
                "israid": True,
                "is_logical": True,
            }
        ]
    )
    assert len(raids) == 1
    assert raids[0]["member_disks"] == [], "md0 must not be a member of itself"


# --- Kubernetes workloads (openmediavault-k8s) ---

_K3S_SERVICE = {"name": "k3s", "title": "Kubernetes", "enabled": True, "running": True}
_K8S_ALL_KEYS = [
    "api-app/deployment/api",
    "broken-app/deployment/broken",
    "db-app/statefulset/db",
    "kube-system/daemonset/agent",
    "paused-app/deployment/paused",
    "web-app/deployment/web",
]


def _k8s_coordinator(hass, config_entry) -> OMVDataUpdateCoordinator:
    """Return a bare coordinator with a mocked API and no data loaded."""
    config_entry.add_to_hass(hass)
    api = Mock()
    api.base_url = "http://192.0.2.10:80"
    api.async_call = AsyncMock()
    return OMVDataUpdateCoordinator(hass, config_entry, api, scan_interval=60)


def _k8s_normalized(coordinator: OMVDataUpdateCoordinator, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize the raw Kubectl payload and index the workloads by workload_key."""
    workloads = coordinator._normalize_k8s_workloads(
        payload["workloads_and_pods"], payload["pod_metrics"], payload["nodes"]
    )
    return {workload["workload_key"]: workload for workload in workloads}


def _k8s_kubectl(payload: dict[str, Any]) -> dict[str, Any]:
    """Map Kubectl.getList types to their raw payloads."""
    return {
        "deployments,statefulsets,daemonsets,pods": payload["workloads_and_pods"],
        "pods.metrics.k8s.io": payload["pod_metrics"],
        "nodes": payload["nodes"],
    }


def _k8s_update_async_call(
    services: list[dict[str, Any]], kubectl: dict[str, Any]
) -> Callable[..., Coroutine[Any, Any, Any]]:
    """Build an RPC fake for a full refresh; ``kubectl`` maps getList types to a payload or exception."""

    async def async_call(service: str, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        """Return the canned response for one RPC (or raise the canned error)."""
        if service == "Kubectl":
            result = kubectl[(params or {})["type"]]
            if isinstance(result, Exception):
                raise result
            return copy.deepcopy(result)
        responses = {
            ("System", "getInformation"): {"hostname": "nas", "version": "8.1.2-1"},
            ("CpuTemp", "get"): {"cputemp": 55.0},
            ("FileSystemMgmt", "enumerateFilesystems"): [],
            ("Services", "getStatus"): services,
            ("Network", "enumerateDevices"): [],
            ("DiskMgmt", "enumerateDevices"): [],
            ("Smart", "getListBg"): [],
            ("Smart", "getList"): {"data": [], "total": 0},
            ("compose", "getContainerList"): {"data": []},
            ("compose", "getFileList"): {"data": []},
            ("Compose", "getVolumesBg"): {"data": []},
            ("Kvm", "getVmList"): {"data": [], "total": 0},
            ("TempMon", "getSensorsList"): {"data": [], "total": 0},
            ("zfs", "listPools"): [],
            ("Nut", "getStats"): "Service disabled",
            ("Rsync", "getList"): [],
            ("Cron", "getList"): [],
            ("MdMgmt", "enumerateDevices"): [],
        }
        return responses[(service, method)]

    return async_call


def _kubectl_calls(api: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return ``(params, kwargs)`` of every Kubectl RPC in call order."""
    return [(call.args[2], call.kwargs) for call in api.async_call.await_args_list if call.args[0] == "Kubectl"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2", 2.0),
        ("0.5", 0.5),
        ("250m", 0.25),
        ("34111n", 0.000034111),
        ("12u", 0.000012),
        ("3500m", 3.5),
        ("54540Ki", 54540 * 1024.0),
        ("512Mi", 512 * 1024.0**2),
        ("1Gi", 1024.0**3),
        ("1Ti", 1024.0**4),
        ("1000k", 1_000_000.0),
        ("1M", 1_000_000.0),
        ("1G", 1_000_000_000.0),
        ("2E", 2e18),
        ("1e3", 1000.0),
        ("1E3", 1000.0),
        ("128974848e0", 128974848.0),
        (" 4 ", 4.0),
        (4, 4.0),
        (0.25, 0.25),
        ("0", 0.0),
    ],
)
def test_parse_k8s_quantity_valid(value: Any, expected: float) -> None:
    """Kubernetes CPU and memory quantities are converted to cores/bytes."""
    assert OMVDataUpdateCoordinator._parse_k8s_quantity(value) == pytest.approx(expected)


@pytest.mark.parametrize(
    "value",
    [None, "", "abc", "12x", "1KiB", "Ki", "m", "1.2.3", "-1", "-250m", "1e999", True, [], {}, "nan", "inf", "x1"],
)
def test_parse_k8s_quantity_rejects_garbage(value: Any) -> None:
    """Anything that is not a finite, non-negative quantity yields None."""
    assert OMVDataUpdateCoordinator._parse_k8s_quantity(value) is None


async def test_normalize_k8s_maps_pods_and_derives_every_state(hass, config_entry, k8s_kubectl_payload) -> None:
    """Pods map to their controllers through ownerReferences; replica counters drive every state."""
    coordinator = _k8s_coordinator(hass, config_entry)
    by_key = _k8s_normalized(coordinator, k8s_kubectl_payload)

    # Sorted, one record per Deployment/StatefulSet/DaemonSet; the namespace-less
    # controller is dropped, and Job, bare and nameless-owner pods attach nowhere.
    assert list(by_key) == _K8S_ALL_KEYS
    all_pods = [pod["name"] for workload in by_key.values() for pod in workload["pods"]]
    assert not {"cleanup-29000000-abcde", "debug-shell", "orphan"} & set(all_pods)
    assert {key: workload["state"] for key, workload in by_key.items()} == {
        "api-app/deployment/api": "degraded",
        "broken-app/deployment/broken": "unavailable",
        "db-app/statefulset/db": "progressing",
        "kube-system/daemonset/agent": "running",
        "paused-app/deployment/paused": "scaled_down",
        "web-app/deployment/web": "running",
    }
    assert {workload["state"] for workload in by_key.values()} == set(K8S_WORKLOAD_STATES)

    web = by_key["web-app/deployment/web"]
    assert (web["namespace"], web["name"], web["kind"]) == ("web-app", "web", "Deployment")
    assert (web["desired"], web["ready"], web["available"], web["updated"]) == (1, 1, 1, 1)
    assert web["pods"] == [
        {
            "name": "web-5f7d8c9b6d-abcde",
            "phase": "Running",
            "ready": True,
            "restarts": 3,
            "terminating": False,
            "grace_period": 30,
        }
    ]
    assert web["restarts"] == 3

    agent = by_key["kube-system/daemonset/agent"]
    assert (agent["kind"], agent["desired"], agent["ready"], agent["available"], agent["updated"]) == (
        "DaemonSet",
        1,
        1,
        1,
        1,
    )
    assert [pod["name"] for pod in agent["pods"]] == ["agent-x7k2p"]

    db = by_key["db-app/statefulset/db"]
    assert [pod["name"] for pod in db["pods"]] == ["db-0", "db-1"]
    assert db["pods"][0]["grace_period"] == 60
    assert db["restarts"] == 2

    # ReplicaSet owner without a pod-template-hash label: the pod is not mapped.
    broken = by_key["broken-app/deployment/broken"]
    assert broken["pods"] == []
    assert broken["restarts"] == 0

    paused = by_key["paused-app/deployment/paused"]
    assert (paused["desired"], paused["pods"], paused["restarts"]) == (0, [], 0)


async def test_normalize_k8s_excludes_terminating_pod_from_restarts(hass, config_entry, k8s_kubectl_payload) -> None:
    """Pods of an older ReplicaSet map to the same Deployment; a terminating pod is listed but not counted."""
    coordinator = _k8s_coordinator(hass, config_entry)
    api = _k8s_normalized(coordinator, k8s_kubectl_payload)["api-app/deployment/api"]

    assert [(pod["name"], pod["terminating"], pod["ready"]) for pod in api["pods"]] == [
        ("api-6c8d9f7b5a-qwert", False, True),
        ("api-6c8d9f7b5a-yuiop", False, False),
        ("api-7d9e8f6a4b-zxcvb", True, True),
    ]
    assert api["pods"][2]["restarts"] == 5
    assert api["pods"][2]["grace_period"] == 45
    assert api["restarts"] == 4


async def test_normalize_k8s_images_and_version(hass, config_entry, k8s_kubectl_payload) -> None:
    """images is sorted and unique; version is the tag of the first template container image."""
    coordinator = _k8s_coordinator(hass, config_entry)
    by_key = _k8s_normalized(coordinator, k8s_kubectl_payload)

    web = by_key["web-app/deployment/web"]
    assert web["images"] == ["docker.io/library/nginx:1.27", "ghcr.io/example/web:2.1.0"]
    assert web["version"] == "2.1.0"
    assert by_key["db-app/statefulset/db"]["version"] == "17"
    assert by_key["kube-system/daemonset/agent"]["version"] == ""  # registry port, no tag
    assert by_key["api-app/deployment/api"]["version"] == ""  # digest only


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("docker.io/library/nginx:1.27", "1.27"),
        ("registry.local:5000/app", ""),
        ("registry.local:5000/app:2.0@sha256:abc", "2.0"),
        ("nginx@sha256:abc", ""),
        ("", ""),
    ],
)
def test_image_tag(image: str, expected: str) -> None:
    """Registry ports and digests are not tags."""
    assert OMVDataUpdateCoordinator._image_tag(image) == expected


async def test_normalize_k8s_sums_metrics_and_cpu_percent(hass, config_entry, k8s_kubectl_payload) -> None:
    """Containers are summed per pod, pods per workload; CPU percent uses both nodes ("4" + "3500m")."""
    coordinator = _k8s_coordinator(hass, config_entry)
    by_key = _k8s_normalized(coordinator, k8s_kubectl_payload)

    web = by_key["web-app/deployment/web"]
    # 250m + 34111n = 250.034 millicores; 512Mi + 54540Ki = 565.26 MiB; 7500m allocatable
    assert web["cpu_millicores"] == 250.034
    assert web["memory_mib"] == 565.3
    assert web["cpu_percent"] == 3.33

    # Unparseable container values and non-dict containers are ignored; the
    # terminating pod still consumes resources and keeps its metrics.
    api = by_key["api-app/deployment/api"]
    assert api["cpu_millicores"] == 101.0
    assert api["memory_mib"] == 65.0
    assert api["cpu_percent"] == 1.35

    db = by_key["db-app/statefulset/db"]
    assert db["cpu_millicores"] == 0.012  # 12u, kept at 3 decimals so idle pods do not read 0
    assert db["memory_mib"] == 1024.0
    assert db["cpu_percent"] == 0.0

    assert by_key["kube-system/daemonset/agent"]["memory_mib"] == 123.0  # 128974848e0 bytes

    for key in ("broken-app/deployment/broken", "paused-app/deployment/paused"):
        assert by_key[key]["cpu_millicores"] is None
        assert by_key[key]["memory_mib"] is None
        assert by_key[key]["cpu_percent"] is None


async def test_normalize_k8s_without_metrics_or_nodes(hass, config_entry, k8s_kubectl_payload) -> None:
    """Missing metrics blank CPU/memory; missing nodes blank only the percentage."""
    coordinator = _k8s_coordinator(hass, config_entry)
    raw = k8s_kubectl_payload["workloads_and_pods"]

    without_metrics = coordinator._normalize_k8s_workloads(raw, [], k8s_kubectl_payload["nodes"])
    assert [workload["workload_key"] for workload in without_metrics] == _K8S_ALL_KEYS
    assert all(w["cpu_millicores"] is None and w["memory_mib"] is None for w in without_metrics)
    assert all(w["cpu_percent"] is None for w in without_metrics)

    without_nodes = coordinator._normalize_k8s_workloads(raw, k8s_kubectl_payload["pod_metrics"], [])
    web = next(w for w in without_nodes if w["workload_key"] == "web-app/deployment/web")
    assert web["cpu_millicores"] == 250.034
    assert web["cpu_percent"] is None


async def test_normalize_k8s_is_defensive_against_malformed_payloads(hass, config_entry) -> None:
    """Garbage records and missing fields never raise."""
    coordinator = _k8s_coordinator(hass, config_entry)
    raw = {
        "total": 5,
        "data": [
            "not-a-dict",
            {"kind": "Deployment", "metadata": None, "spec": [], "status": "x"},
            {"kind": "Deployment", "metadata": {"name": "lonely", "namespace": "ns"}},
            {"kind": "Pod", "metadata": {"name": "p", "namespace": "ns", "ownerReferences": "bogus"}},
            {"kind": "Pod", "metadata": {"name": "q", "namespace": "ns", "ownerReferences": ["bogus"]}},
        ],
    }

    workloads = coordinator._normalize_k8s_workloads(raw, {"data": [{"metadata": {}}, 3]}, None)

    assert len(workloads) == 1
    lonely = workloads[0]
    assert lonely["workload_key"] == "ns/deployment/lonely"
    assert lonely["desired"] == 1  # spec.replicas absent -> default 1
    assert lonely["state"] == "unavailable"
    assert (lonely["images"], lonely["version"], lonely["pods"]) == ([], "", [])


@pytest.mark.parametrize(
    "services",
    [
        [],
        [{"name": "compose", "title": "Docker Compose", "enabled": True, "running": True}],
        [{**_K3S_SERVICE, "enabled": False, "running": False}],
    ],
)
async def test_k8s_no_kubectl_call_without_enabled_k3s_service(
    hass, config_entry, k8s_kubectl_payload, services
) -> None:
    """Without an enabled k3s service no Kubectl RPC is issued and both keys are empty."""
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(
        side_effect=_k8s_update_async_call(services, _k8s_kubectl(k8s_kubectl_payload))
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert _kubectl_calls(coordinator.api) == []
    assert data["k8s_workloads"] == []
    assert data["k8s_summary"] == {}


async def test_k8s_update_fetches_workloads_metrics_and_nodes(hass, config_entry, k8s_kubectl_payload) -> None:
    """With k3s enabled three Kubectl.getList calls run; metrics and nodes without retries."""
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(
        side_effect=_k8s_update_async_call([_K3S_SERVICE], _k8s_kubectl(k8s_kubectl_payload))
    )
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert _kubectl_calls(coordinator.api) == [
        ({"type": "deployments,statefulsets,daemonsets,pods", "start": 0, "limit": -1}, {"max_retries": 3}),
        ({"type": "pods.metrics.k8s.io", "start": 0, "limit": -1}, {"max_retries": 0}),
        ({"type": "nodes", "start": 0, "limit": -1}, {"max_retries": 0}),
    ]
    assert [workload["workload_key"] for workload in data["k8s_workloads"]] == _K8S_ALL_KEYS
    assert data["k8s_summary"] == {
        "workload_total": 6,
        "workload_running": 2,
        "workload_not_running": 4,
        "pod_total": 6,
        "pod_running": 5,
    }
    assert "k8s_workloads" not in coordinator.degraded_collections


async def test_k8s_metrics_failure_keeps_workloads(hass, config_entry, k8s_kubectl_payload) -> None:
    """A missing metrics-server only blanks CPU/memory; workloads stay and nothing is degraded."""
    kubectl = _k8s_kubectl(k8s_kubectl_payload)
    kubectl["pods.metrics.k8s.io"] = OMVApiError("RPC Kubectl.getList failed: the server doesn't have a resource type")
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(side_effect=_k8s_update_async_call([_K3S_SERVICE], kubectl))
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert [workload["workload_key"] for workload in data["k8s_workloads"]] == _K8S_ALL_KEYS
    assert all(w["cpu_percent"] is None and w["memory_mib"] is None for w in data["k8s_workloads"])
    assert not coordinator.degraded_collections


async def test_k8s_workload_fetch_failure_marks_collection_degraded(hass, config_entry, k8s_kubectl_payload) -> None:
    """A failed workload fetch is flagged (Issue #118), skips the follow-up calls and blanks the summary."""
    kubectl = _k8s_kubectl(k8s_kubectl_payload)
    kubectl["deployments,statefulsets,daemonsets,pods"] = OMVConnectionError("timeout")
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(side_effect=_k8s_update_async_call([_K3S_SERVICE], kubectl))
    await coordinator.async_init({"hostname": "nas", "version": "8.1.2-1"})

    data = await coordinator._async_update_data()

    assert data["k8s_workloads"] == []
    assert data["k8s_summary"] == {}
    assert coordinator.filter_data_by_selection(data, {})["k8s_summary"] == {}
    assert "k8s_workloads" in coordinator.degraded_collections
    assert [params["type"] for params, _ in _kubectl_calls(coordinator.api)] == [
        "deployments,statefulsets,daemonsets,pods"
    ]


async def test_k8s_node_cache_is_time_based(hass, config_entry, k8s_kubectl_payload) -> None:
    """Nodes are fetched on the first poll, then again only after _K8S_NODES_REFRESH_SECONDS."""
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(return_value=k8s_kubectl_payload["nodes"])

    for offset in (0, _K8S_NODES_REFRESH_SECONDS - 1):
        with patch("custom_components.omv.coordinator.time.monotonic", return_value=1000.0 + offset):
            nodes = await coordinator._async_fetch_k8s_nodes()
    assert coordinator.api.async_call.await_count == 1
    assert [node["metadata"]["name"] for node in nodes] == ["omv-node", "omv-node-2"]

    with patch(
        "custom_components.omv.coordinator.time.monotonic",
        return_value=1000.0 + _K8S_NODES_REFRESH_SECONDS,
    ):
        await coordinator._async_fetch_k8s_nodes()
    assert coordinator.api.async_call.await_count == 2


async def test_k8s_node_cache_retries_while_empty_and_keeps_old_on_failure(
    hass, config_entry, k8s_kubectl_payload
) -> None:
    """An empty cache is refetched every poll; a failed refresh keeps the old cache."""
    coordinator = _k8s_coordinator(hass, config_entry)
    coordinator.api.async_call = AsyncMock(side_effect=OMVApiError("boom"))

    assert await coordinator._async_fetch_k8s_nodes() == []
    assert await coordinator._async_fetch_k8s_nodes() == []
    assert coordinator.api.async_call.await_count == 2

    coordinator.api.async_call = AsyncMock(return_value=k8s_kubectl_payload["nodes"])
    cached = await coordinator._async_fetch_k8s_nodes()
    assert len(cached) == 2

    coordinator.api.async_call = AsyncMock(side_effect=OMVApiError("boom"))
    coordinator._k8s_nodes_last_poll = -_K8S_NODES_REFRESH_SECONDS
    assert await coordinator._async_fetch_k8s_nodes() == cached
    assert coordinator.api.async_call.await_count == 1


async def test_filter_data_by_selection_k8s_workloads(hass, config_entry, k8s_kubectl_payload) -> None:
    """No selection passes everything; a selection filters and re-summarizes on the filtered services."""
    coordinator = _k8s_coordinator(hass, config_entry)
    workloads = list(_k8s_normalized(coordinator, k8s_kubectl_payload).values())
    data = {"service": [_K3S_SERVICE], "k8s_workloads": workloads, "k8s_summary": {}}

    unfiltered = coordinator.filter_data_by_selection(data, {})
    assert [workload["workload_key"] for workload in unfiltered["k8s_workloads"]] == _K8S_ALL_KEYS
    assert unfiltered["k8s_summary"]["workload_total"] == 6

    selected = coordinator.filter_data_by_selection(
        data,
        {CONF_SELECTED_K8S_WORKLOADS: ["api-app/deployment/api", "web-app/deployment/web"]},
    )
    assert [workload["workload_key"] for workload in selected["k8s_workloads"]] == [
        "api-app/deployment/api",
        "web-app/deployment/web",
    ]
    assert selected["k8s_summary"] == {
        "workload_total": 2,
        "workload_running": 1,
        "workload_not_running": 1,
        "pod_total": 3,
        "pod_running": 2,
    }
    # Like compose, de-selecting the k3s service hides the summary.
    assert coordinator.filter_data_by_selection(data, {CONF_SELECTED_SERVICES: ["ssh"]})["k8s_summary"] == {}
    assert len(data["k8s_workloads"]) == 6
    assert coordinator.filter_data_by_selection({}, {})["k8s_workloads"] == []
    assert coordinator.filter_data_by_selection({}, {})["k8s_summary"] == {}


async def test_build_inventory_lists_k8s_workloads(hass, config_entry, k8s_kubectl_payload) -> None:
    """The options flow offers every workload with a namespace / name (kind) label."""
    coordinator = _k8s_coordinator(hass, config_entry)
    workloads = list(_k8s_normalized(coordinator, k8s_kubectl_payload).values())

    options = OMVDataUpdateCoordinator.build_inventory({"k8s_workloads": [*workloads, "bogus", {}]})[
        CONF_SELECTED_K8S_WORKLOADS
    ]

    assert [option["value"] for option in options] == _K8S_ALL_KEYS
    assert {"value": "web-app/deployment/web", "label": "web-app / web (Deployment)"} in options
    assert {"value": "kube-system/daemonset/agent", "label": "kube-system / agent (DaemonSet)"} in options


async def test_recreate_k8s_pods_uses_fixed_timeout_and_skips_terminating(coordinator) -> None:
    """One Kubectl.delete per live pod, sequentially, each with the fixed 10 s read timeout."""
    coordinator.api.async_call = AsyncMock(return_value=None)
    workload = {
        "namespace": "ns",
        "pods": [
            {"name": "p-0", "terminating": False, "grace_period": 0},
            {"name": "p-old", "terminating": True, "grace_period": 45},
            {"name": "p-600", "terminating": False, "grace_period": 600},
            "not-a-pod",
        ],
    }

    assert await coordinator.async_recreate_k8s_pods(workload) == 2

    assert [(call.args, call.kwargs) for call in coordinator.api.async_call.await_args_list] == [
        (("Kubectl", "delete", {"type": "pod", "name": "p-0", "namespace": "ns"}), {"max_retries": 0, "timeout": 10}),
        (("Kubectl", "delete", {"type": "pod", "name": "p-600", "namespace": "ns"}), {"max_retries": 0, "timeout": 10}),
    ]
    assert _K8S_DELETE_TIMEOUT == 10


@pytest.mark.parametrize(
    ("namespace", "pod_name"),
    [
        ("Bad_NS", "ok-pod"),
        ("ok-ns", "pod; rm -rf /"),
        ("ok-ns", "-leading-dash"),
        ("ok-ns", "x" * 254),
        ("", "ok-pod"),
        ("ok-ns", None),
    ],
)
async def test_recreate_k8s_pods_rejects_invalid_names(coordinator, namespace, pod_name) -> None:
    """Names that are not DNS-1123 are rejected before any RPC is issued."""
    coordinator.api.async_call = AsyncMock()
    workload = {
        "namespace": namespace,
        "pods": [{"name": "valid-first", "terminating": False}, {"name": pod_name, "terminating": False}],
    }

    with pytest.raises(ValueError):
        await coordinator.async_recreate_k8s_pods(workload)
    coordinator.api.async_call.assert_not_awaited()


async def test_recreate_k8s_pods_read_timeout_counts_as_requested(coordinator, caplog) -> None:
    """An OMVTimeoutError (request sent, no answer yet) is logged at DEBUG and the next pod follows."""
    coordinator.api.async_call = AsyncMock(side_effect=[OMVTimeoutError("read"), None])
    workload = {"namespace": "db-app", "pods": [{"name": "db-0"}, {"name": "db-1"}]}

    with caplog.at_level(logging.DEBUG, logger="custom_components.omv.coordinator"):
        assert await coordinator.async_recreate_k8s_pods(workload) == 2

    records = [record for record in caplog.records if record.name == "custom_components.omv.coordinator"]
    assert not [record for record in records if record.levelno >= logging.INFO]
    assert "Kubectl.delete pod=db-app/db-0 timed out after 10s, pod still terminating" in [
        record.getMessage() for record in records
    ]


async def test_recreate_k8s_pods_on_real_api_distinguishes_read_and_connect_timeouts(coordinator) -> None:
    """Through OMVAPI: an aiohttp read timeout counts as sent, a connect timeout raises."""
    api = OMVAPI(hass=coordinator.hass, host="192.0.2.10", username="admin", password="***")
    api._session_id = "sess1"
    await api._async_ensure_session()
    coordinator.api = api
    workload = {"namespace": "ns", "pods": [{"name": "p-1"}, {"name": "p-2"}]}

    try:
        with aioresponses() as mocked:
            mocked.post("http://192.0.2.10:80/rpc.php", exception=aiohttp.SocketTimeoutError("read"))
            mocked.post("http://192.0.2.10:80/rpc.php", payload={"response": None, "error": None})
            assert await coordinator.async_recreate_k8s_pods(workload) == 2

        with aioresponses() as mocked:
            mocked.post("http://192.0.2.10:80/rpc.php", exception=aiohttp.ConnectionTimeoutError("connect"))
            with pytest.raises(OMVConnectionError) as exc_info:
                await coordinator.async_recreate_k8s_pods(workload)
        assert not isinstance(exc_info.value, OMVTimeoutError)
    finally:
        await api.async_close()
