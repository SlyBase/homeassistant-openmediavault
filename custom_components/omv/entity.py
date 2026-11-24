"""Shared entity classes for the OpenMediaVault integration."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import OMVDataUpdateCoordinator


def device_info_fields(info: DeviceInfo) -> dict:
    """Return DeviceInfo as a plain mapping, compatible with dict-style consumers.

    ``DeviceInfo`` became a dataclass in Home Assistant 2026.11; reading it via
    ``.as_dict()`` keeps dict-style unpacking/lookup working while also being
    a plain mapping on the older TypedDict-based HA versions.
    """
    return info.as_dict() if hasattr(info, "as_dict") else info


def _normalized_device_value(value: Any) -> str | None:
    """Return a cleaned device metadata value or None for placeholders."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text or text.lower() == "unknown":
        return None
    return text


def _slugify_object_id_part(value: Any) -> str:
    """Return a Home-Assistant-friendly slug for object IDs."""
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text or "omv"


def get_hostname_slug(coordinator: OMVDataUpdateCoordinator) -> str:
    """Return a stable hostname slug for object IDs."""
    hwinfo = coordinator.data.get("hwinfo", {})
    if isinstance(hwinfo, dict):
        hostname = str(hwinfo.get("hostname") or "").strip()
        if hostname:
            return _slugify_object_id_part(hostname)

    if coordinator.config_entry.unique_id:
        return _slugify_object_id_part(coordinator.config_entry.unique_id)

    return _slugify_object_id_part(coordinator.config_entry.title or DOMAIN)


def build_host_object_id(
    coordinator: OMVDataUpdateCoordinator,
    *parts: Any,
) -> str:
    """Build a host-qualified suggested object ID."""
    normalized_parts = [_slugify_object_id_part(get_hostname_slug(coordinator))]
    normalized_parts.extend(_slugify_object_id_part(part) for part in parts if str(part or "").strip())
    return "_".join(part for part in normalized_parts if part)


def _build_disk_device_name(disk: dict[str, Any], disk_key: str) -> str:
    """Build a readable Home Assistant device name for physical and logical disks."""
    storage_label = _normalized_device_value(disk.get("storage_label"))
    vendor = _normalized_device_value(disk.get("vendor"))
    model = _normalized_device_value(disk.get("model"))
    if storage_label and _is_generic_storage_label(disk_key, storage_label):
        storage_label = None

    if disk.get("israid") or disk.get("is_logical"):
        name = f"RAID {disk_key}"
        if storage_label:
            name = f"{name} ({storage_label})"
        return name

    readable_parts = _deduplicated_vendor_model(vendor, model)
    if readable_parts:
        name = " ".join(readable_parts)
        if storage_label:
            name = f"{name} ({storage_label})"
        return f"{name} [{disk_key}]"

    return f"Disk {disk_key}"


def _deduplicated_vendor_model(vendor: str | None, model: str | None) -> list[str]:
    """Return vendor and model without duplicated vendor prefixes."""
    if vendor and model and model.casefold().startswith(vendor.casefold()):
        return [model]
    return [part for part in (vendor, model) if part]


def _is_generic_storage_label(disk_key: str, label: str) -> bool:
    """Return whether a storage label is only a device or partition reference."""
    normalized = label.strip()
    if normalized.startswith("/dev/"):
        normalized = normalized[5:]
    if normalized.startswith("mapper/"):
        normalized = normalized[len("mapper/") :]
    if normalized == disk_key:
        return True
    return bool(re.fullmatch(rf"{re.escape(disk_key)}(?:p\d+|\d+)", normalized))


def _build_disk_device_model(disk: dict[str, Any]) -> str | None:
    """Return a concise device model string."""
    raid_level = _normalized_device_value(disk.get("raid_level"))
    if disk.get("israid") or disk.get("is_logical"):
        source = _normalized_device_value(disk.get("storage_source"))
        if source == "zfs":
            base_model = "Linux MD RAID backed by ZFS"
        else:
            base_model = _normalized_device_value(disk.get("model")) or "Linux MD RAID"
        if raid_level and raid_level != "unknown":
            return f"{base_model} ({raid_level})"
        return base_model
    return _normalized_device_value(disk.get("model"))


def _get_disk_by_key(
    coordinator: OMVDataUpdateCoordinator,
    disk_key: str,
) -> dict[str, Any] | None:
    """Return the normalized disk record for a disk key."""
    for source in (
        coordinator.data.get("disk", []),
        coordinator._inventory_source.get("disk", []),
    ):
        match = next(
            (item for item in source if isinstance(item, dict) and str(item.get("disk_key") or "") == disk_key),
            None,
        )
        if match is not None:
            return match
    return None


def _require_device_id(device_id: str | None) -> str:
    """Return a pre-registered device registry id.

    ``coordinator.hub_device_id``/``project_device_ids`` are populated by
    ``__init__._async_register_hierarchy_devices`` before any platform is set
    up (Issue #83), so every ``DeviceInfo`` built afterwards must find a real
    id here — a ``None`` means that setup ordering was violated.

    Args:
        device_id: The cached hub or compose-project device id.

    Returns:
        The device id.

    Raises:
        RuntimeError: If the device hierarchy has not been registered yet.
    """
    if device_id is None:
        raise RuntimeError("Device hierarchy not registered before entity setup")
    return device_id


def _hub_device_id(coordinator: OMVDataUpdateCoordinator) -> str | None:
    """Return the pre-registered hub device registry id, tolerating a missing attribute.

    ``hub_device_id`` was added to :class:`OMVDataUpdateCoordinator` in 2.8.0. If a
    stale pre-2.8.0 ``coordinator.py`` is loaded next to the 2.8.0 ``entity.py``
    (incomplete HACS update, orphaned ``__pycache__``), reading the attribute
    directly would crash entry setup with ``AttributeError`` before any cleanup
    or logging could run. ``getattr`` maps that mixed-version scenario onto the
    controlled ``RuntimeError`` from :func:`_require_device_id` instead
    (Issue #88).

    Args:
        coordinator: The data update coordinator.

    Returns:
        The hub device registry id, or ``None`` if the attribute is absent or unset.
    """
    return getattr(coordinator, "hub_device_id", None)


def get_hub_device_info(coordinator: OMVDataUpdateCoordinator) -> DeviceInfo:
    """Return the OMV hub device info."""
    hwinfo = coordinator.data.get("hwinfo", {})
    entry = coordinator.config_entry
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"OMV ({hwinfo.get('hostname', 'Unknown')})",
        manufacturer="OpenMediaVault",
        model=hwinfo.get("cpuModel") or "OpenMediaVault",
        hw_version=hwinfo.get("kernel") or None,
        sw_version=hwinfo.get("version") or None,
        configuration_url=coordinator.api.base_url,
    )


def get_disk_device_identifier(coordinator: OMVDataUpdateCoordinator, disk_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a disk."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:disk:{disk_key}")


def get_compose_project_device_identifier(coordinator: OMVDataUpdateCoordinator, project_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a compose project."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:compose_project:{project_key}")


def get_container_device_identifier(coordinator: OMVDataUpdateCoordinator, container_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a container."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:container:{container_key}")


def get_filesystem_device_identifier(coordinator: OMVDataUpdateCoordinator, fs_uuid: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a filesystem."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:filesystem:{fs_uuid}")


def get_vm_device_identifier(coordinator: OMVDataUpdateCoordinator, vm_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a KVM virtual machine."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:vm:{vm_key}")


def get_zfs_pool_device_identifier(coordinator: OMVDataUpdateCoordinator, pool_name: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a ZFS pool."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:zfs_pool:{pool_name}")


def get_zfs_dataset_device_identifier(coordinator: OMVDataUpdateCoordinator, dataset_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a ZFS dataset."""
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:zfs_dataset:{dataset_key}")


def get_k8s_workload_device_identifier(coordinator: OMVDataUpdateCoordinator, workload_key: str) -> tuple[str, str]:
    """Return the stable device registry identifier tuple for a Kubernetes workload.

    Args:
        coordinator: The data update coordinator.
        workload_key: The workload's ``"<namespace>/<kind_lower>/<name>"`` key.

    Returns:
        The ``(DOMAIN, "<entry_id>:k8s_workload:<workload_key>")`` identifier.
    """
    return (DOMAIN, f"{coordinator.config_entry.entry_id}:k8s_workload:{workload_key}")


def disk_is_smart_eligible(disk: dict[str, Any]) -> bool:
    """Return True if a disk should receive SMART-derived entities.

    Mirrors the coordinator's SMART attribute skip list: SD cards (mmcblk),
    optical drives (sr) and bcache devices do not support SMART (Issue #144
    follow-up — they kept permanently unknown SMART sensors).
    """
    return not (
        disk.get("israid")
        or disk.get("is_logical")
        or disk.get("is_virtual")
        or str(disk.get("devicename") or "").startswith(("mmcblk", "sr", "bcache"))
    )


def get_disk_device_info(
    coordinator: OMVDataUpdateCoordinator,
    disk: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a disk-attached entity."""
    disk_key = str(disk.get("disk_key") or disk.get("devicename") or "")
    manufacturer = _normalized_device_value(disk.get("vendor"))
    if disk.get("israid") or disk.get("is_logical"):
        manufacturer = manufacturer or "OpenMediaVault"

    return DeviceInfo(
        identifiers={get_disk_device_identifier(coordinator, disk_key)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=_build_disk_device_name(disk, disk_key),
        manufacturer=manufacturer,
        model=_build_disk_device_model(disk),
        hw_version=_normalized_device_value(disk.get("serialnumber")) or disk_key,
        configuration_url=coordinator.api.base_url,
    )


def _format_filesystem_type_label(fs_type: str) -> str:
    """Return a human-readable type prefix for virtual filesystem devices."""
    lowered = fs_type.lower()
    if lowered.startswith("fuse."):
        inner = fs_type[5:]
        return inner.title() if inner else "FUSE"
    _TYPE_LABELS: dict[str, str] = {
        "nfs": "NFS",
        "nfs4": "NFS",
        "cifs": "CIFS",
        "smbfs": "SMB",
        "sshfs": "SSHFS",
        "9p": "9P",
        "virtiofs": "VirtioFS",
        "overlay": "Overlay",
    }
    return _TYPE_LABELS.get(lowered, fs_type)


def _build_standalone_filesystem_device_info(
    coordinator: OMVDataUpdateCoordinator,
    filesystem: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a filesystem without a parent disk."""
    fs_uuid = str(filesystem.get("uuid") or "")
    fs_type = _normalized_device_value(filesystem.get("type")) or "unknown"
    label = _normalized_device_value(filesystem.get("label"))
    mountdir = _normalized_device_value(filesystem.get("mountdir"))

    type_label = _format_filesystem_type_label(fs_type)
    display = label or mountdir or fs_uuid
    name = f"{type_label} ({display})" if display else type_label

    return DeviceInfo(
        identifiers={get_filesystem_device_identifier(coordinator, fs_uuid)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=name,
        manufacturer="OpenMediaVault",
        model=fs_type,
        hw_version=fs_uuid,
        configuration_url=coordinator.api.base_url,
    )


def get_filesystem_device_info(
    coordinator: OMVDataUpdateCoordinator,
    filesystem: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a filesystem entity."""
    disk_key = str(filesystem.get("disk_key") or "")
    if disk_key and (disk := _get_disk_by_key(coordinator, disk_key)) is not None:
        return get_disk_device_info(coordinator, disk)
    fs_uuid = str(filesystem.get("uuid") or "")
    if fs_uuid:
        return _build_standalone_filesystem_device_info(coordinator, filesystem)
    return get_hub_device_info(coordinator)


def get_zfs_pool_device_info(
    coordinator: OMVDataUpdateCoordinator,
    pool: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a ZFS pool — a logical device distinct from its members.

    A ZFS pool spans a set of member disks, so it gets its own ``DeviceInfo``
    (analogous to md RAID devices) instead of resolving to one member's
    physical-disk device (Issue #113). The pool name is the stable key.
    """
    pool_name = str(pool.get("name") or "")
    return DeviceInfo(
        identifiers={get_zfs_pool_device_identifier(coordinator, pool_name)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=f"ZFS Pool {pool_name}",
        manufacturer="OpenMediaVault",
        model="ZFS Pool",
        configuration_url=coordinator.api.base_url,
    )


def get_storage_device_info(
    coordinator: OMVDataUpdateCoordinator,
    item: dict[str, Any],
) -> DeviceInfo:
    """Return the most specific storage device info for an item.

    ZFS pools get their own logical device (Issue #113) — a pool spans a
    set of member disks, so attributing it to the first member's physical
    disk would merge all of its entities into that one disk. Every other
    storage item resolves its ``disk_key`` to the owning disk device.
    """
    if _is_zfs_pool_item(item):
        return get_zfs_pool_device_info(coordinator, item)
    disk_key = str(item.get("disk_key") or "")
    if disk_key and (disk := _get_disk_by_key(coordinator, disk_key)) is not None:
        return get_disk_device_info(coordinator, disk)
    return get_hub_device_info(coordinator)


def _is_zfs_pool_item(item: dict[str, Any]) -> bool:
    """Return whether a normalized storage item is a ZFS pool record.

    Only pool records carry the ``lastscrub`` field; RAID and network
    collection records do not, so this is a precise discriminator for the
    shared ``get_storage_device_info`` router (Issue #113).
    """
    return "lastscrub" in item


def get_zfs_dataset_device_info(
    coordinator: OMVDataUpdateCoordinator,
    dataset: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a ZFS dataset entity.

    A dataset gets its own logical device carrying its full path
    (e.g. ``pool1/containers/immich``), so the pool → dataset →
    sub-dataset hierarchy stays visible and a dataset is never
    mislabelled as a pool (Issue #113). The device nests under its
    owning pool via ``via_device_id``; when the pool record is gone
    it falls back to the hub device.
    """
    dataset_key = str(dataset.get("dataset_key") or dataset.get("path") or "")
    pool_name = str(dataset.get("pool") or "")
    via_device_id = _require_device_id(
        coordinator.zfs_pool_device_ids.get(pool_name, _hub_device_id(coordinator))
        if pool_name
        else _hub_device_id(coordinator)
    )
    return DeviceInfo(
        identifiers={get_zfs_dataset_device_identifier(coordinator, dataset_key)},
        via_device_id=via_device_id,
        name=f"ZFS Dataset {dataset_key}",
        manufacturer="OpenMediaVault",
        model="ZFS Dataset",
        configuration_url=coordinator.api.base_url,
    )


def get_compose_project_device_info(
    coordinator: OMVDataUpdateCoordinator,
    project: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a compose project entity."""
    project_key = str(project.get("project_key") or project.get("name") or "")
    project_name = _normalized_device_value(project.get("name")) or project_key
    return DeviceInfo(
        identifiers={get_compose_project_device_identifier(coordinator, project_key)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=f"Compose {project_name}",
        manufacturer="Docker Compose",
        model="Compose Project",
        configuration_url=coordinator.api.base_url,
    )


def _container_display_name(data: dict[str, Any]) -> str:
    """Return the most useful display name for a container-backed device."""
    return str(data.get("container_name") or data.get("name") or data.get("container_key") or "").strip()


def get_container_device_info(
    coordinator: OMVDataUpdateCoordinator,
    container: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a Docker container entity."""
    container_key = str(container.get("container_key") or container.get("name") or "")
    project_key = str(container.get("project_key") or "")
    via_device_id = _require_device_id(
        coordinator.project_device_ids.get(project_key, _hub_device_id(coordinator))
        if project_key
        else _hub_device_id(coordinator)
    )
    display_name = _container_display_name(container)
    return DeviceInfo(
        identifiers={get_container_device_identifier(coordinator, container_key)},
        via_device_id=via_device_id,
        name=f"Container {display_name or container_key}",
        manufacturer="Docker",
        model=_normalized_device_value(container.get("image")) or "Docker Container",
        sw_version=_normalized_device_value(container.get("version")),
        configuration_url=coordinator.api.base_url,
    )


def get_vm_device_info(
    coordinator: OMVDataUpdateCoordinator,
    vm: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a KVM virtual machine entity."""
    vm_key = str(vm.get("vm_key") or vm.get("name") or "")
    display_name = _normalized_device_value(vm.get("name")) or vm_key
    return DeviceInfo(
        identifiers={get_vm_device_identifier(coordinator, vm_key)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=f"VM {display_name}",
        manufacturer="QEMU/KVM",
        model="Virtual Machine",
        configuration_url=coordinator.api.base_url,
    )


def _k8s_image_tag(image: str) -> str | None:
    """Return the tag of a container image reference, if it has one.

    Args:
        image: Image reference such as ``docker.io/library/nginx:1.27`` or
            ``nginx@sha256:<digest>`` (registry ports are not mistaken for tags).

    Returns:
        The tag (``"1.27"``), or ``None`` for untagged/digest-only references.
    """
    reference = image.split("@", 1)[0]
    last_segment = reference.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return None
    return _normalized_device_value(last_segment.rsplit(":", 1)[1])


def get_k8s_workload_device_info(
    coordinator: OMVDataUpdateCoordinator,
    workload: dict[str, Any],
) -> DeviceInfo:
    """Return device info for a Kubernetes workload (Deployment/StatefulSet/DaemonSet).

    Args:
        coordinator: The data update coordinator.
        workload: A normalized record from ``coordinator.data["k8s_workloads"]``.

    Returns:
        A device named ``Kubernetes <namespace>/<name>`` below the hub device,
        with the workload kind as model and the first image tag as
        ``sw_version``.
    """
    workload_key = str(workload.get("workload_key") or "")
    namespace = str(workload.get("namespace") or "")
    name = str(workload.get("name") or workload_key)
    images = workload.get("images")
    first_image = str(images[0]) if isinstance(images, list) and images else ""
    return DeviceInfo(
        identifiers={get_k8s_workload_device_identifier(coordinator, workload_key)},
        via_device_id=_require_device_id(_hub_device_id(coordinator)),
        name=f"Kubernetes {namespace}/{name}" if namespace else f"Kubernetes {name}",
        manufacturer="Kubernetes",
        model=_normalized_device_value(workload.get("kind")) or "Workload",
        sw_version=_k8s_image_tag(first_image) if first_image else None,
        configuration_url=coordinator.api.base_url,
    )


class OMVEntity(CoordinatorEntity[OMVDataUpdateCoordinator]):
    """Base entity for the OMV integration."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: OMVDataUpdateCoordinator,
        uid_suffix: str,
        device_info: DeviceInfo | None = None,
    ) -> None:
        """Initialize the base entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}-{uid_suffix}"
        self._attr_device_info = device_info or get_hub_device_info(coordinator)
