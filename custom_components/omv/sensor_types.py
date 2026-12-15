"""Sensor descriptions for the OpenMediaVault integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfDataRate,
    UnitOfFrequency,
    UnitOfInformation,
    UnitOfTemperature,
    UnitOfTime,
)

from .const import K8S_WORKLOAD_STATES


@dataclass(frozen=True, kw_only=True)
class OMVSensorDescription(SensorEntityDescription):
    """Describe an OMV sensor."""

    data_path: str
    value_fn: Callable[[dict[str, Any]], Any]
    extra_attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    is_collection: bool = False
    collection_key: str | None = None
    name_key: str | None = None


def _filesystem_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common filesystem attributes."""
    return {
        "label": data.get("label"),
        "type": data.get("type"),
        "devicefile": data.get("devicefile"),
        "canonicaldevicefile": data.get("canonicaldevicefile"),
        "parentdevicefile": data.get("parentdevicefile"),
        "mountpoint": data.get("mountdir"),
        "disk_key": data.get("disk_key"),
        "total": data.get("size"),
        "used": data.get("used"),
        "available": data.get("available"),
        "free_percentage": data.get("free_percentage"),
    }


def _disk_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common disk attributes."""
    return {
        "disk_key": data.get("disk_key"),
        "devicefile": data.get("canonicaldevicefile") or data.get("devicefile"),
        "model": data.get("model"),
        "serial": data.get("serialnumber"),
        "size": data.get("size"),
        "vendor": data.get("vendor"),
        "overall_status": data.get("overallstatus"),
        "raid_level": data.get("raid_level"),
        "storage_source": data.get("storage_source"),
        "storage_label": data.get("storage_label"),
        "used_size": data.get("used_size_gb"),
        "free_size": data.get("free_size_gb"),
        "used_percentage": data.get("used_percentage"),
        "free_percentage": data.get("free_percentage"),
    }


SYSTEM_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="cpu_utilization",
        translation_key="cpu_utilization",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:cpu-64-bit",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: data.get("cpuUtilization"),
        extra_attrs_fn=lambda data: {
            "cpu_model": data.get("cpuModel"),
            "kernel": data.get("kernel"),
            "load_average_1min": data.get("loadAverage", {}).get("1min"),
            "load_average_5min": data.get("loadAverage", {}).get("5min"),
            "load_average_15min": data.get("loadAverage", {}).get("15min"),
        },
    ),
    OMVSensorDescription(
        key="memory_usage",
        translation_key="memory_usage",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:memory",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: data.get("memUsage"),
        extra_attrs_fn=lambda data: {
            "memory_total": data.get("memTotal"),
            "memory_used": data.get("memUsed"),
        },
    ),
    OMVSensorDescription(
        key="memory_total",
        translation_key="memory_total",
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        icon="mdi:memory",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: round(data["memTotal"] / 1024 / 1024) if data.get("memTotal") else None,
    ),
    OMVSensorDescription(
        key="memory_used",
        translation_key="memory_used",
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        icon="mdi:memory",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: round(data["memUsed"] / 1024 / 1024) if data.get("memUsed") else None,
    ),
    OMVSensorDescription(
        key="cpu_temperature",
        translation_key="cpu_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        icon="mdi:thermometer",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: data.get("cputemp"),
    ),
    OMVSensorDescription(
        key="uptime",
        translation_key="uptime",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-outline",
        data_path="hwinfo",
        value_fn=lambda data: data.get("uptimeEpoch"),
    ),
    OMVSensorDescription(
        key="available_package_updates",
        translation_key="available_package_updates",
        icon="mdi:package-up",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="hwinfo",
        value_fn=lambda data: data.get("availablePkgUpdates"),
        extra_attrs_fn=lambda data: {
            "pkg_updates_available": data.get("pkgUpdatesAvailable"),
        },
    ),
    OMVSensorDescription(
        key="load_average_1min",
        translation_key="load_average_1min",
        icon="mdi:gauge",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        data_path="hwinfo",
        value_fn=lambda data: data.get("loadAverage", {}).get("1min"),
    ),
    OMVSensorDescription(
        key="load_average_5min",
        translation_key="load_average_5min",
        icon="mdi:gauge",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        data_path="hwinfo",
        value_fn=lambda data: data.get("loadAverage", {}).get("5min"),
    ),
    OMVSensorDescription(
        key="load_average_15min",
        translation_key="load_average_15min",
        icon="mdi:gauge",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        data_path="hwinfo",
        value_fn=lambda data: data.get("loadAverage", {}).get("15min"),
    ),
)

GPU_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="gpu_load",
        translation_key="gpu_load",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:expansion-card",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="gpu",
        value_fn=lambda data: data.get("load_percent"),
        extra_attrs_fn=lambda data: {
            "vendor": data.get("vendor"),
            "model": data.get("model"),
            "cur_freq_mhz": data.get("cur_freq"),
            "max_freq_mhz": data.get("max_freq"),
        },
    ),
    OMVSensorDescription(
        key="gpu_cur_freq",
        translation_key="gpu_cur_freq",
        native_unit_of_measurement=UnitOfFrequency.MEGAHERTZ,
        icon="mdi:chip",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="gpu",
        value_fn=lambda data: data.get("cur_freq"),
    ),
)

UPS_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="ups_battery_charge",
        translation_key="ups_battery_charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        data_path="nut",
        value_fn=lambda data: data.get("battery_charge"),
        extra_attrs_fn=lambda data: {
            "status": data.get("status"),
            "model": data.get("model"),
        },
    ),
    OMVSensorDescription(
        key="ups_battery_runtime",
        translation_key="ups_battery_runtime",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        data_path="nut",
        value_fn=lambda data: data.get("battery_runtime"),
    ),
    OMVSensorDescription(
        key="ups_load",
        translation_key="ups_load",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:flash",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="nut",
        value_fn=lambda data: data.get("load"),
    ),
)


COMPOSE_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="docker_container_total",
        translation_key="docker_container_total",
        icon="mdi:docker",
        data_path="compose_summary",
        value_fn=lambda data: data.get("total"),
        extra_attrs_fn=lambda data: {
            "running": data.get("running"),
            "not_running": data.get("not_running"),
        },
    ),
    OMVSensorDescription(
        key="docker_container_running",
        translation_key="docker_container_running",
        icon="mdi:docker",
        data_path="compose_summary",
        value_fn=lambda data: data.get("running"),
        extra_attrs_fn=lambda data: {
            "total": data.get("total"),
            "not_running": data.get("not_running"),
        },
    ),
    OMVSensorDescription(
        key="docker_container_not_running",
        translation_key="docker_container_not_running",
        icon="mdi:docker",
        data_path="compose_summary",
        value_fn=lambda data: data.get("not_running"),
        extra_attrs_fn=lambda data: {
            "total": data.get("total"),
            "running": data.get("running"),
        },
    ),
)


def _compose_project_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common compose project attributes."""
    return {
        "project": data.get("name"),
        "uuid": data.get("uuid"),
        "status": data.get("status"),
        "uptime": data.get("uptime"),
        "service": data.get("service_name"),
        "image": data.get("image"),
        "description": data.get("description"),
        "ports": data.get("ports"),
        "container_total": data.get("container_total"),
        "container_running": data.get("container_running"),
        "container_not_running": data.get("container_not_running"),
    }


def _container_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common Docker container attributes."""
    return {
        "container_key": data.get("container_key"),
        "container_id": data.get("container_id"),
        "image": data.get("image"),
        "version": data.get("version"),
        "project": data.get("project_name"),
        "project_uuid": data.get("project_uuid"),
        "service": data.get("compose_service"),
        "state": data.get("state"),
        "status_detail": data.get("status_detail"),
        "project_status": data.get("project_status"),
        "project_uptime": data.get("project_uptime"),
        "running": data.get("running"),
        "created_at": data.get("created_at"),
        "started_at": data.get("started_at"),
    }


def _vm_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common KVM virtual machine attributes."""
    return {
        "vm_key": data.get("vm_key"),
        "uuid": data.get("uuid"),
        "autostart": data.get("autostart"),
        "memory": data.get("memory"),
        "vcpu": data.get("vcpu"),
    }


def _container_volume_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return common Docker container volume attributes."""
    return {
        "volume": data.get("name"),
        "source": data.get("source"),
        "destination": data.get("destination"),
        "mountpoint": data.get("mountpoint"),
        "driver": data.get("driver"),
        "container": data.get("container_name"),
        "container_key": data.get("container_key"),
        "project": data.get("project_name"),
        "image": data.get("image"),
        "version": data.get("version"),
    }


COMPOSE_PROJECT_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="compose_project_status",
        translation_key="compose_project_status",
        icon="mdi:text-box-outline",
        data_path="compose_projects",
        is_collection=True,
        collection_key="project_key",
        name_key="name",
        value_fn=lambda data: data.get("status"),
        extra_attrs_fn=_compose_project_attrs,
    ),
    OMVSensorDescription(
        key="compose_project_total",
        translation_key="compose_project_total",
        icon="mdi:docker",
        data_path="compose_projects",
        is_collection=True,
        collection_key="project_key",
        name_key="name",
        value_fn=lambda data: data.get("container_total"),
        extra_attrs_fn=_compose_project_attrs,
    ),
    OMVSensorDescription(
        key="compose_project_running",
        translation_key="compose_project_running",
        icon="mdi:docker",
        data_path="compose_projects",
        is_collection=True,
        collection_key="project_key",
        name_key="name",
        value_fn=lambda data: data.get("container_running"),
        extra_attrs_fn=_compose_project_attrs,
    ),
    OMVSensorDescription(
        key="compose_project_not_running",
        translation_key="compose_project_not_running",
        icon="mdi:docker",
        data_path="compose_projects",
        is_collection=True,
        collection_key="project_key",
        name_key="name",
        value_fn=lambda data: data.get("container_not_running"),
        extra_attrs_fn=_compose_project_attrs,
    ),
)


CONTAINER_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="container_state",
        translation_key="container_state",
        icon="mdi:docker",
        data_path="compose",
        is_collection=True,
        collection_key="container_key",
        name_key="name",
        value_fn=lambda data: data.get("state"),
        extra_attrs_fn=_container_attrs,
    ),
    OMVSensorDescription(
        key="container_created_at",
        translation_key="container_created_at",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:calendar-clock",
        data_path="compose",
        is_collection=True,
        collection_key="container_key",
        name_key="name",
        value_fn=lambda data: data.get("created_at"),
        extra_attrs_fn=_container_attrs,
    ),
    OMVSensorDescription(
        key="container_started_at",
        translation_key="container_started_at",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-outline",
        data_path="compose",
        is_collection=True,
        collection_key="container_key",
        name_key="name",
        value_fn=lambda data: data.get("started_at"),
        extra_attrs_fn=_container_attrs,
    ),
    OMVSensorDescription(
        key="container_version",
        translation_key="container_version",
        icon="mdi:tag-outline",
        data_path="compose",
        is_collection=True,
        collection_key="container_key",
        name_key="name",
        value_fn=lambda data: data.get("version") or None,
        extra_attrs_fn=_container_attrs,
    ),
)


CONTAINER_VOLUME_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="container_volume_size",
        translation_key="container_volume_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="compose_volumes",
        is_collection=True,
        collection_key="volume_key",
        name_key="display_name",
        value_fn=lambda data: data.get("size_gb"),
        extra_attrs_fn=_container_volume_attrs,
    ),
)


VM_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="vm_state",
        translation_key="vm_state",
        icon="mdi:server",
        data_path="kvm",
        is_collection=True,
        collection_key="vm_key",
        name_key="name",
        value_fn=lambda data: data.get("state"),
        extra_attrs_fn=_vm_attrs,
    ),
)


def _k8s_workload_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Return the Kubernetes workload state attributes.

    Args:
        data: A normalized record from ``coordinator.data["k8s_workloads"]``.

    Returns:
        Workload key, namespace, kind, name, replica counters, pod count and
        images of the workload. Pod names are deliberately not exposed: they
        change on every recreation and would churn the recorder.
    """
    pods = [pod for pod in data.get("pods") or [] if isinstance(pod, dict)]
    return {
        "workload_key": data.get("workload_key"),
        "namespace": data.get("namespace"),
        "kind": data.get("kind"),
        "name": data.get("name"),
        "desired_replicas": data.get("desired"),
        "ready_replicas": data.get("ready"),
        "available_replicas": data.get("available"),
        "updated_replicas": data.get("updated"),
        "pod_count": len(pods),
        "images": data.get("images"),
    }


K8S_WORKLOAD_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="k8s_workload_state",
        translation_key="k8s_workload_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(K8S_WORKLOAD_STATES),
        icon="mdi:kubernetes",
        data_path="k8s_workloads",
        is_collection=True,
        collection_key="workload_key",
        name_key="name",
        value_fn=lambda data: data.get("state"),
        extra_attrs_fn=_k8s_workload_attrs,
    ),
    OMVSensorDescription(
        key="k8s_workload_restarts",
        translation_key="k8s_workload_restarts",
        icon="mdi:restart",
        # The sum can drop on rollouts and scale-downs (new pods start at 0),
        # so it is a measurement rather than a monotonic total.
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        data_path="k8s_workloads",
        is_collection=True,
        collection_key="workload_key",
        name_key="name",
        value_fn=lambda data: data.get("restarts"),
    ),
    OMVSensorDescription(
        key="k8s_workload_cpu",
        translation_key="k8s_workload_cpu",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:cpu-64-bit",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        data_path="k8s_workloads",
        is_collection=True,
        collection_key="workload_key",
        name_key="name",
        value_fn=lambda data: data.get("cpu_percent"),
        extra_attrs_fn=lambda data: {"cpu_millicores": data.get("cpu_millicores")},
    ),
    OMVSensorDescription(
        key="k8s_workload_memory",
        translation_key="k8s_workload_memory",
        native_unit_of_measurement=UnitOfInformation.MEBIBYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:memory",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        data_path="k8s_workloads",
        is_collection=True,
        collection_key="workload_key",
        name_key="name",
        value_fn=lambda data: data.get("memory_mib"),
    ),
)


K8S_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="k8s_workload_total",
        translation_key="k8s_workload_total",
        icon="mdi:kubernetes",
        data_path="k8s_summary",
        value_fn=lambda data: data.get("workload_total"),
        extra_attrs_fn=lambda data: {
            "running": data.get("workload_running"),
            "not_running": data.get("workload_not_running"),
            "pod_total": data.get("pod_total"),
            "pod_running": data.get("pod_running"),
        },
    ),
    OMVSensorDescription(
        key="k8s_workload_running",
        translation_key="k8s_workload_running",
        icon="mdi:kubernetes",
        data_path="k8s_summary",
        value_fn=lambda data: data.get("workload_running"),
        extra_attrs_fn=lambda data: {
            "total": data.get("workload_total"),
            "not_running": data.get("workload_not_running"),
        },
    ),
    OMVSensorDescription(
        key="k8s_workload_not_running",
        translation_key="k8s_workload_not_running",
        icon="mdi:kubernetes",
        data_path="k8s_summary",
        value_fn=lambda data: data.get("workload_not_running"),
        extra_attrs_fn=lambda data: {
            "total": data.get("workload_total"),
            "running": data.get("workload_running"),
        },
    ),
)


DISK_SENSOR = OMVSensorDescription(
    key="disk",
    translation_key="disk_temperature",
    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    device_class=SensorDeviceClass.TEMPERATURE,
    icon="mdi:harddisk",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    value_fn=lambda data: data.get("temperature"),
    extra_attrs_fn=lambda data: {
        **_disk_attrs(data),
        "smart_details": data.get("smart_details"),
        "smart_attributes": data.get("smart_attributes"),
        "raw_read_error_rate": data.get("Raw_Read_Error_Rate"),
        "spin_up_time": data.get("Spin_Up_Time"),
        "start_stop_count": data.get("Start_Stop_Count"),
        "reallocated_sector_ct": data.get("Reallocated_Sector_Ct"),
        "seek_error_rate": data.get("Seek_Error_Rate"),
        "load_cycle_count": data.get("Load_Cycle_Count"),
        "udma_crc_error_count": data.get("UDMA_CRC_Error_Count"),
        "multi_zone_error_rate": data.get("Multi_Zone_Error_Rate"),
    },
)

DISK_SMART_STATUS_SENSOR = OMVSensorDescription(
    key="disk_smart_status",
    translation_key="disk_smart_status",
    icon="mdi:shield-check",
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    value_fn=lambda data: str(data.get("overallstatus") or "unknown"),
    extra_attrs_fn=lambda data: {"overall_status": data.get("overallstatus")},
)

DISK_WEAR_LEVEL_SENSOR = OMVSensorDescription(
    key="disk_wear_level",
    translation_key="disk_wear_level",
    native_unit_of_measurement=PERCENTAGE,
    icon="mdi:chart-donut",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("wear_percent"),
    extra_attrs_fn=lambda data: {
        "nvme_health": data.get("nvme_health"),
        "smart_attributes": data.get("smart_attributes"),
    },
)

DISK_DATA_WRITTEN_SENSOR = OMVSensorDescription(
    key="disk_data_written",
    translation_key="disk_data_written",
    native_unit_of_measurement=UnitOfInformation.TERABYTES,
    device_class=SensorDeviceClass.DATA_SIZE,
    state_class=SensorStateClass.TOTAL_INCREASING,
    suggested_display_precision=1,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("data_written_tb"),
)

DISK_DATA_READ_SENSOR = OMVSensorDescription(
    key="disk_data_read",
    translation_key="disk_data_read",
    native_unit_of_measurement=UnitOfInformation.TERABYTES,
    device_class=SensorDeviceClass.DATA_SIZE,
    state_class=SensorStateClass.TOTAL_INCREASING,
    suggested_display_precision=1,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("data_read_tb"),
)

DISK_USED_PERCENT_SENSOR = OMVSensorDescription(
    key="disk_used_percent",
    translation_key="disk_used_percent",
    native_unit_of_measurement=PERCENTAGE,
    icon="mdi:harddisk",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("used_percentage"),
    extra_attrs_fn=_disk_attrs,
)

DISK_FREE_PERCENT_SENSOR = OMVSensorDescription(
    key="disk_free_percent",
    translation_key="disk_free_percent",
    native_unit_of_measurement=PERCENTAGE,
    icon="mdi:harddisk",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("free_percentage"),
    extra_attrs_fn=_disk_attrs,
)

DISK_USED_SIZE_SENSOR = OMVSensorDescription(
    key="disk_used_size",
    translation_key="disk_used_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database-arrow-up",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("used_size_gb"),
    extra_attrs_fn=_disk_attrs,
)

DISK_FREE_SIZE_SENSOR = OMVSensorDescription(
    key="disk_free_size",
    translation_key="disk_free_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database-arrow-down",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("free_size_gb"),
    extra_attrs_fn=_disk_attrs,
)

DISK_TOTAL_SIZE_SENSOR = OMVSensorDescription(
    key="disk_total_size",
    translation_key="disk_total_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="disk",
    is_collection=True,
    collection_key="disk_key",
    name_key="devicename",
    value_fn=lambda data: data.get("total_size_gb"),
    extra_attrs_fn=_disk_attrs,
)

FILESYSTEM_SENSOR = OMVSensorDescription(
    key="filesystem",
    translation_key="filesystem_used_percent",
    native_unit_of_measurement=PERCENTAGE,
    icon="mdi:harddisk",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="fs",
    is_collection=True,
    collection_key="uuid",
    name_key="label",
    value_fn=lambda data: data.get("percentage"),
    extra_attrs_fn=_filesystem_attrs,
)

FILESYSTEM_FREE_PERCENT_SENSOR = OMVSensorDescription(
    key="filesystem_free_percent",
    translation_key="filesystem_free_percent",
    native_unit_of_measurement=PERCENTAGE,
    icon="mdi:harddisk",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="fs",
    is_collection=True,
    collection_key="uuid",
    name_key="label",
    value_fn=lambda data: data.get("free_percentage"),
    extra_attrs_fn=_filesystem_attrs,
)

FILESYSTEM_USED_SIZE_SENSOR = OMVSensorDescription(
    key="filesystem_used_size",
    translation_key="filesystem_used_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database-arrow-up",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="fs",
    is_collection=True,
    collection_key="uuid",
    name_key="label",
    value_fn=lambda data: data.get("used"),
    extra_attrs_fn=_filesystem_attrs,
)

FILESYSTEM_FREE_SIZE_SENSOR = OMVSensorDescription(
    key="filesystem_free_size",
    translation_key="filesystem_free_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database-arrow-down",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="fs",
    is_collection=True,
    collection_key="uuid",
    name_key="label",
    value_fn=lambda data: data.get("available"),
    extra_attrs_fn=_filesystem_attrs,
)

FILESYSTEM_TOTAL_SIZE_SENSOR = OMVSensorDescription(
    key="filesystem_total_size",
    translation_key="filesystem_total_size",
    native_unit_of_measurement=UnitOfInformation.GIGABYTES,
    icon="mdi:database",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="fs",
    is_collection=True,
    collection_key="uuid",
    name_key="label",
    value_fn=lambda data: data.get("size"),
    extra_attrs_fn=_filesystem_attrs,
)

NETWORK_TX_SENSOR = OMVSensorDescription(
    key="network_tx",
    translation_key="network_tx",
    native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
    icon="mdi:upload-network-outline",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="network",
    is_collection=True,
    collection_key="uuid",
    name_key="devicename",
    value_fn=lambda data: data.get("tx"),
    extra_attrs_fn=lambda data: {
        "type": data.get("type"),
        "method": data.get("method"),
        "address": data.get("address"),
        "netmask": data.get("netmask"),
        "gateway": data.get("gateway"),
        "mtu": data.get("mtu"),
        "link": data.get("link"),
        "wol": data.get("wol"),
    },
)

NETWORK_RX_SENSOR = OMVSensorDescription(
    key="network_rx",
    translation_key="network_rx",
    native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
    icon="mdi:download-network-outline",
    state_class=SensorStateClass.MEASUREMENT,
    data_path="network",
    is_collection=True,
    collection_key="uuid",
    name_key="devicename",
    value_fn=lambda data: data.get("rx"),
    extra_attrs_fn=lambda data: {
        "type": data.get("type"),
        "method": data.get("method"),
        "address": data.get("address"),
        "netmask": data.get("netmask"),
        "gateway": data.get("gateway"),
        "mtu": data.get("mtu"),
        "link": data.get("link"),
        "wol": data.get("wol"),
    },
)

RAID_SENSOR = OMVSensorDescription(
    key="raid",
    translation_key="raid",
    icon="mdi:harddisk-plus",
    data_path="raid",
    is_collection=True,
    collection_key="device",
    name_key="device",
    value_fn=lambda data: data.get("health"),
    extra_attrs_fn=lambda data: {
        "devicefile": data.get("devicefile"),
        "disk_key": data.get("disk_key"),
        "member_disks": data.get("member_disks", []),
        "health": data.get("health"),
        "state": data.get("state"),
        "level": data.get("level"),
        "health_indicator": data.get("health_indicator"),
        "action_percent": data.get("action_percent"),
    },
)

ZFS_POOL_SENSOR = OMVSensorDescription(
    key="zfs_pool",
    translation_key="zfs_pool",
    icon="mdi:database-cog",
    data_path="zfs",
    is_collection=True,
    collection_key="name",
    name_key="name",
    value_fn=lambda data: data.get("state") or data.get("health"),
    extra_attrs_fn=lambda data: {
        "label": data.get("name"),
        "disk_key": data.get("disk_key"),
        "mountpoint": data.get("mountpoint"),
        "size": data.get("size"),
        "alloc": data.get("alloc"),
        "free": data.get("free"),
        "available": data.get("available"),
        "fragmentation": data.get("fragmentation"),
        "capacity": data.get("capacity"),
    },
)

ZFS_POOL_EXTRA_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="zfs_pool_last_scrub",
        translation_key="zfs_pool_last_scrub",
        icon="mdi:history",
        entity_category=EntityCategory.DIAGNOSTIC,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("lastscrub"),
        extra_attrs_fn=lambda data: {"label": data.get("name"), "scrubstate": data.get("scrubstate")},
    ),
    OMVSensorDescription(
        key="zfs_pool_dataset_count",
        translation_key="zfs_pool_dataset_count",
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("dataset_count"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_snapshot_count",
        translation_key="zfs_pool_snapshot_count",
        icon="mdi:camera-burst",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("snapshot_count"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_total_size",
        translation_key="zfs_pool_total_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("size"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_used_size",
        translation_key="zfs_pool_used_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database-arrow-up",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("alloc"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_free_size",
        translation_key="zfs_pool_free_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database-arrow-down",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("free") or data.get("available"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_used_percent",
        translation_key="zfs_pool_used_percent",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:harddisk",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: data.get("capacity"),
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
    OMVSensorDescription(
        key="zfs_pool_free_percent",
        translation_key="zfs_pool_free_percent",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:harddisk",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs",
        is_collection=True,
        collection_key="name",
        name_key="name",
        value_fn=lambda data: round(100.0 - data["capacity"], 1) if data.get("capacity") is not None else None,
        extra_attrs_fn=lambda data: {"label": data.get("name")},
    ),
)

ZFS_DATASET_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="zfs_dataset_used",
        translation_key="zfs_dataset_used",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs_datasets",
        is_collection=True,
        collection_key="dataset_key",
        name_key="path",
        value_fn=lambda data: data.get("used_gb"),
        extra_attrs_fn=lambda data: {
            "mountpoint": data.get("mountpoint"),
            "pool": data.get("pool"),
            "type": data.get("type"),
            "compression": data.get("compression"),
            "available_gb": data.get("available_gb"),
            "total_gb": data.get("total_gb"),
        },
    ),
    OMVSensorDescription(
        key="zfs_dataset_free",
        translation_key="zfs_dataset_free",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database-arrow-down",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs_datasets",
        is_collection=True,
        collection_key="dataset_key",
        name_key="path",
        value_fn=lambda data: data.get("available_gb"),
    ),
    OMVSensorDescription(
        key="zfs_dataset_total",
        translation_key="zfs_dataset_total",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="zfs_datasets",
        is_collection=True,
        collection_key="dataset_key",
        name_key="path",
        value_fn=lambda data: data.get("total_gb"),
    ),
)

TEMPMON_SENSORS: tuple[OMVSensorDescription, ...] = (
    OMVSensorDescription(
        key="tempmon_temperature",
        translation_key="tempmon_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        icon="mdi:thermometer",
        state_class=SensorStateClass.MEASUREMENT,
        data_path="tempmon",
        is_collection=True,
        collection_key="sensor_key",
        name_key="name",
        value_fn=lambda data: data.get("temperature"),
        extra_attrs_fn=lambda data: {"group": data.get("widgetgroup") or None},
    ),
)
