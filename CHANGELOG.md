# Changelog

## [2.10.3] - 2026-11-29

### Added

- Kubernetes workload monitoring via the `openmediavault-k8s` plugin: one device per Deployment/StatefulSet/DaemonSet with state (`running`/`progressing`/`degraded`/`unavailable`/`scaled_down`), pod restarts, CPU (% of node allocatable, 2 decimals; `cpu_millicores` attribute with 3 decimals so idle workloads do not read 0) and memory (MiB) sensors, gated on the enabled `k3s` service so hosts without the plugin issue no Kubectl RPC.
- Coordinator data keys `k8s_workloads` (one `Kubectl.getList` for workloads + pods, a separate one for metrics-server PodMetrics, node allocatable CPU cached for ~60 cycles) and `k8s_summary`.
- Hub-level Kubernetes summary sensors: workloads total, running, not running (only when the `k3s` service exists).
- "Recreate pods" button per Kubernetes workload: deletes each non-terminating pod via `Kubectl.delete` (DNS-1123-validated names, fixed 10 s per-call timeout; a client timeout means the delete was requested and the pod is still terminating, so it is logged at INFO instead of failing, because aborting the call does not cancel the delete on OMV).
- Options flow selection `selected_k8s_workloads` (all workloads when unset); de-selected or deleted workloads are pruned from the registry, except on a refresh whose Kubectl fetch failed (Issue #118 guard).
- `OMVAPI.async_call` / `_async_raw_call` accept an optional keyword-only per-call `timeout` (seconds), sent as a per-request `aiohttp.ClientTimeout`.
- `_fetch_optional` accepts an optional `collection` name that records a failed fetch in `degraded_collections`.
- English, German, Dutch, Brazilian Portuguese and Swedish translations for all Kubernetes entities, states, the option and the `k8s_command_failed` error.

### Documentation

- README: "Kubernetes (openmediavault-k8s)" section (requirements, entities, recreate-pods semantics, RPC cost, selection incl. the opt-in step for existing installations); `CLAUDE.md`: `k8s_workloads`/`k8s_summary` data keys and the verified Kubectl RPC facts.

### Fixed

- Smoke-test CI gate sends the workflow token to the check-runs API and polls the PR head SHA instead of the merge commit, so it no longer fails with curl exit 22 (HTTP error) on PRs such as #159.
- `DeviceInfo` is now read via a `device_info_fields()` helper (`as_dict()` when available, plain mapping otherwise) instead of dict-style `**` unpacking and `.get()`, which HA 2026.12 deprecates and HA 2027.12 would reject (Issue #163).

## [2.10.2] - 2026-11-19

### Fixed

- SD cards (`mmcblk`), optical drives (`sr`) and `bcache` devices no longer get SMART-derived entities (status, attributes, bad-sector/CRC binary sensors) that stayed permanently `unknown` — entity eligibility now mirrors the coordinator's SMART attribute skip list (Issue #144 follow-up).
- Bad-sector and CRC-error binary sensors read `unavailable` instead of a permanent `unknown` when the disk does not report the underlying SMART attribute (e.g. USB-SATA bridges without SMART attribute support); they become available automatically once the attribute arrives (Issue #144 follow-up).

## [2.10.1] - 2026-11-19

### Fixed

- Disk selection saved before 2.10.0 (stored as `/dev/sdX` device names) keeps working after the stable disk-identifier change: the selection filter now matches both the stable `disk_key` and the device name, so previously selected disks no longer disappear from the filtered data and lose their entities/device to the stale-cleanup pass (Issue #144 follow-up — lost RAID-member temperature/SMART entities after updating to 2.10.0).
- The disk-registry migration now runs against the full disk inventory instead of the selection-filtered data, so disks hidden by a legacy selection are still retargeted in place before stale cleanup runs (Issue #144 follow-up).
- The disk-registry migration only rewrites entity `unique_id`s that actually end in the old disk key; filesystem sensors sharing the disk device (keyed by filesystem UUID) are no longer corrupted by the rewrite (Issue #144 follow-up).
- SMART attributes are no longer skipped for internal SATA disks just because the port reports hotplug-capable (e.g. Odroid HC4); only USB devices are pre-skipped (Issue #144 follow-up).
- An md array without a known member list (no `openmediavault-md` plugin) is no longer recorded as its own member (Issue #144 follow-up).

### Documentation

- README: note that the `openmediavault-md` plugin is required on OMV 7/8 for RAID member detection (Issue #144 follow-up).

## [2.10.0] - 2026-11-19

### Added

- `py.typed` (PEP 561) so the integration is fully type-checkable, plus version-agnostic typing fixes: typed `Store[dict[str, Any]]` and `RepairsFlowResult` annotation. `mypy --strict` passes with 0 errors at the target HA 2026.8.0 (Platinum `strict-typing` rule, PR #140).
- `tests/test_diagnostics.py` lifts diagnostics coverage from 0% (Silver `test-coverage` rule, PR #140).

### Changed

- Service registration moved from `async_setup_entry` to module-level `async_setup` (Bronze `action-setup` rule); service handlers validate the config entry and raise `ServiceValidationError` when it is missing or not loaded (PR #140).
- `PARALLEL_UPDATES` added to all five entity platforms: 0 for coordinator-fed sensor/binary_sensor, 1 for command platforms button/switch/update (Silver `parallel-updates` rule, PR #140).

### Fixed

- Disk devices and entities now keep a stable identity across reboots: their identifier is derived from the stable `/dev/disk/by-id` link (WWN or serial+port) instead of the volatile `/dev/sdX` name, with a `/dev/disk/by-path` fallback, then the hardware serial number (Proxmox-style), and the device name as a last resort (Issue #144). When a physical disk is re-lettered by the kernel after a reboot (e.g. `sdj` → `sdi`), its entity `unique_id` and device identifier stay stable, so long-term statistics and dashboards are no longer fragmented or orphaned. A one-time registry migration retargets existing disk devices/entities from the old `sdX` identifier to the stable identifier in place, preserving user customizations and long-term statistics; when the device name changed after a reboot before the migration ran, it falls back to matching the device by its serial number (stored on `hw_version`) so the disk is not orphaned. A duplicate candidate (a USB controller sharing one serial across ports) falls through to the next step — serial, then device name — so the disks remain distinct (Issue #665).

### Notes

- ZFS pools/datasets, md RAID arrays, filesystems, VMs, containers, compose projects and network interfaces are unaffected — their identifiers were already stable (pool name, dataset path, md array name, filesystem UUID, libvirt name, service name, interface UUID).

## [2.9.4] - 2026-10-30

### Fixed

- ZFS pool sensors now expose a `label` attribute (the pool name), matching filesystem sensors; ZFS filesystems are no longer offered in the filesystem selection because they produce no filesystem entities (Issue #113, PR #141).
- All ZFS pool sensors (size, capacity, scrub and count) now expose the `label` attribute, not only the pool health sensor (follow-up to PR #141).

## [2.9.3] - 2026-10-29

### Fixed

- `OMVAPI` now obtains its HTTP session via HA's `async_create_clientsession` helper instead of instantiating `aiohttp.ClientSession` directly, satisfying the `inject-websession` quality-scale rule. The session still uses its own cookie jar (login-notification dedup, Issue #62) and honors `verify_ssl`; `async_close` now detaches the HA-managed session instead of closing it, and the session is auto-detached on HA shutdown / config entry unload (Issue #133).

## [2.9.2] - 2026-10-28

### Fixed

- `FileSystemMgmt.enumerateFilesystems` is now cached on the SMART polling interval (`smart_interval`) instead of being fetched on every coordinator cycle. On OMV, this RPC runs `blkid`, which probes every block device and keeps disks active, preventing HDD spindown (Issue #134). Filesystem entities keep their last known values between polls, mirroring the disk inventory cache from Issue #115.

## [2.9.1] - 2026-10-21

### Fixed

- `DiskMgmt.enumerateDevices` is now cached on the SMART polling interval (`smart_interval`) instead of being fetched on every coordinator cycle. On OMV, this RPC triggers `smartctl` via `omv-engined`, which keeps disks active and prevents HDD spindown (Issue #115). CPU, RAM, temperature and service data continue to update at the normal scan interval; disk inventory refreshes at the longer SMART cadence.
- Stale registry cleanup no longer deletes disk and filesystem devices and entities when a refresh's core inventory call (`DiskMgmt.enumerateDevices` or `FileSystemMgmt.enumerateFilesystems`) fails. Pruning now runs only against a verified complete inventory (Issue #118, PR #119).

## [2.9.0] - 2026-10-09

### Added

- ZFS datasets now get their own logical device carrying their full path (e.g. `pool1/containers/immich`), nested under their owning pool via `via_device_id`, so the pool → dataset → sub-dataset hierarchy stays visible and a dataset is never mislabelled as a pool (Issue #113, PR #114).
- ZFS pool devices now expose dedicated capacity sensors — total size, used size, free size, used % and free % — and dataset devices expose used/free/total size sensors, so the storage metrics that beta.6 removed from member disks are back on the pool/dataset devices where they belong (Issue #113, PR #114).

### Fixed

- A ZFS pool no longer appears as a duplicate `ZFS Dataset <pool>` device: the coordinator now suppresses the pool's root dataset (whose path equals the pool name and contains no `/`), since a pool is not a dataset under itself (Issue #113, PR #114).
- ZFS pool/dataset device grouping reworked (Issue #113, follow-up to PR #114): OMV 8's `zfs.listPools` returns one record per tree level (pool + all datasets), so the coordinator now filters out dataset records from `data["zfs"]` — only true top-level pools get their own logical device (scrub button, pool binary sensors), eliminating the duplicate "ZFS Pool <short name>" device per dataset. ZFS filesystem records from `enumerateFilesystems` are excluded from disk storage-metric projection and filesystem sensors, so pool labels and capacity metrics no longer leak onto the first member disk.
- ZFS pools now get their own logical device (`zfs_pool:<name>`) instead of being merged into the first member disk's physical-disk device: pool sensors, scrub/remove buttons, and datasets no longer land on a member disk, and pool metrics are no longer projected onto the member disk's name (Issue #113, PR #114).
- Restored the valid parenthesized form of `except (TypeError, ValueError)` in `coordinator.py` and `binary_sensor_types.py` (a Python-2-only syntax that was a hard `SyntaxError` in Python 3 and broke the `test` CI job), with `# fmt: skip` keeping `ruff format` green (PR #114).

## [2.8.2] - 2026-09-28

### Fixed

- On OMV 8, md RAID arrays no longer report a hardcoded "clean" health when a member disk is removed: the `MdMgmt.enumerateDevices` fetch gate is widened from "7 <= omv_version < 8" to "omv_version >= 7", so OMV 8 now returns the real mdadm state (e.g. `degraded`) through the existing `MdMgmt` path instead of falling through to the synthetic logical-storage path (Issue #93, PR #97).
- The `available_package_updates` sensor now declares `state_class=SensorStateClass.MEASUREMENT`, so its count is exposed as a numeric state that can be logged cleanly (Issue #106, PR #107).

### Changed

- Migrated the test-suite's device-registry lookups from the deprecated `device_registry.async_get_device` to `async_get_device_by_identifier` (HA 2026.9+ reports the old API as an error), so `pytest-homeassistant-custom-component==0.13.365` runs clean again (PR #96).

## [2.8.1] - 2026-09-09

### Fixed

- Hardened `entity.py`'s `hub_device_id` lookups (disk, filesystem, compose project, container, VM devices) behind a `getattr`-based helper so a stale pre-2.8.0 `coordinator.py` loaded alongside the 2.8.0 files — an incomplete HACS update or an orphaned `__pycache__` — surfaces as a controlled `RuntimeError` from `_require_device_id` instead of an uncaught `AttributeError` that aborts entry setup before any cleanup or logging runs (Issue #88).
- Added a startup integrity check in `async_setup_entry` that fails fast with a clear, actionable message (remove `custom_components/omv` including its `__pycache__` and reinstall, then restart) when the loaded coordinator class predates 2.8.0, closing the OMV API session on that path (Issue #88).
- Added regression tests covering the missing-attribute scenario and the consistency-check failure path.

## [2.8.0] - 2026-09-03

### Fixed

- Replaced the deprecated `via_device` device-registry parameter with `via_device_id` across all disk, filesystem, compose project, container, and VM devices; the hub device and every compose-project device are now pre-registered before platform setup so their real registry ids are available when child `DeviceInfo` objects are built (Issue #83).
- Fixed 22 latent mypy type errors in `omv_api.py`, `coordinator.py`, `sensor.py`, and `config_flow.py` (unrelated to Issue #83, previously hidden by a mypy parser crash on the installed Home Assistant package) — includes a genuine `ClientSession.post(ssl=...)` type-safety fix and migrating `config_flow.py`'s step return types from the deprecated generic `FlowResult` to `ConfigFlowResult`.
- CI's `lint` and `test` jobs (`.github/workflows/ci.yml`) still set up Python 3.13, so the `test` job failed to install `pytest-homeassistant-custom-component==0.13.355` (which now requires Python ≥3.14) after the Python 3.14.2+ floor was introduced above — blocking the `release` job that depends on it. Both jobs now set up Python 3.14, and `requires-python` in `pyproject.toml` is raised to `>=3.14.2` to match.
- Raising ruff's `target-version` to `py314` (to match the new Python floor) made its formatter adopt PEP 758 unparenthesized multi-exception syntax; reformatted the two affected `except (TypeError, ValueError):` clauses in `binary_sensor_types.py` and `coordinator.py` to `except TypeError, ValueError:` to pass `ruff format --check` in CI.
- The pre-commit hook (`.pre-commit-config.yaml`) pinned `ruff-pre-commit` to `v0.9.10`, which predates the `py314` target-version value and rejected the config outright; bumped it to `v0.16.5` to match the version already pinned in `pyproject.toml`'s dev dependencies.

### Changed

- Raised the minimum supported Home Assistant version to 2026.8.0 (`hacs.json`), which is required for `via_device_id` support and, as a consequence, itself now needs Python 3.14.2+ to run.

## [2.7.0] - 2026-08-27

### Added

- Per-instance option to disable the Home Assistant `update` entity for OMV package updates while keeping the pending-update-count sensor working (Issue #66).
- New "Reachable" connectivity binary sensor reflecting the live per-poll success/failure state of the most recent OMV connection attempt, independent of the cached-data fallback below (Issue #82).
- New `max_consecutive_failures` option (default 3) bounding how many consecutive failed polls are bridged with cached data before entities go unavailable (Issue #82).

### Changed

- The cached-data fallback introduced for Issue #26 is now bounded to `max_consecutive_failures` consecutive failed polls instead of serving stale data indefinitely; entities go `unavailable` once the threshold is exceeded, and recover automatically on the next successful poll. The Wake-on-LAN button remains always available (it sends a local UDP broadcast and never touches the OMV API), but the Standby button now correctly follows normal availability since it requires a live connection (Issue #82).

## [2.6.7] - 2026-08-04

### Fixed

- The update-entity install action no longer reports success when the OMV-side `apt-get`/`dpkg` command itself failed (e.g. a host with an interrupted dpkg state). `Exec.isRunning` returns HTTP 500 both when the bgproc status file was cleaned up after a successful run and when the underlying command failed; only the former is now treated as "completed" — the latter's real error message is surfaced to HA instead of being silently swallowed (`update.py`).

## [2.6.6] - 2026-08-04

### Fixed

- Compose containers no longer drop out of `selected_containers` (losing custom entity names/enabled state) after an image update recreates them. Docker assigns a new runtime container id on every recreate (`compose down && up`), but the compose-assigned name is unchanged; `container_key` is now derived from the name instead of the ephemeral id (`coordinator.py`, Issue #71).
- Existing container devices/entities registered under the old id-keyed scheme are migrated in place to the new name-keyed one on first setup after upgrade, preserving custom names/enabled state instead of losing them a final time (`__init__.py`, Issue #71).

## [2.6.5] - 2026-07-30

### Fixed

- `CpuTemp.get` no longer retries with exponential backoff and logs an ERROR on every coordinator poll when the OMV `cpu-temp` command fails permanently (e.g. no hardware sensors on virtualized/Proxmox OMV hosts) — it now fails fast (`max_retries=0`) and logs at DEBUG instead (Issue #67).

## [2.6.4] - 2026-07-14

### Fixed

- OMV no longer sends a "login from browser" notification email on every re-login / HA restart (Issue #62). OMV suppresses repeat login notifications when the requesting browser resends the persistent `OPENMEDIAVAULT-LOGIN-*` dedup cookie it sets on first login; the integration now captures that cookie, persists its name per config entry in an HA `Store`, and replays it into the aiohttp cookie jar on every session (re)creation and after HA restarts (`omv_api.py`, `__init__.py`, `const.py`). The first login of a fresh setup still notifies, as intended.
- HA Smoke Test no longer fails on Dependabot PRs. Dependabot `pull_request` runs cannot read Actions secrets, so the Infisical credential fetch always failed with "Missing universal auth credentials"; the deploy/verify job is now skipped for `dependabot[bot]` (`.github/workflows/smoke-test.yml`).

## [2.6.3] - 2026-07-05

### Added

- SSD/NVMe endurance sensors per disk (Issue #54): wear level (%), total data written (TB) and total data read (TB). NVMe values come from the `smartctl` health log via `Smart.getExtendedInformation` (`Percentage Used`, `Data Units Written/Read`; full health log exposed as attributes), SATA SSD values from the wear SMART attributes (`Wear_Leveling_Count`, `SSD_Life_Left`, `Media_Wearout_Indicator`, `Percent_Lifetime_Remain`, `Total_LBAs_Written/Read`). Entities are only created when the drive reports the data; all fetches follow the SMART polling interval.

## [2.6.2] - 2026-07-05

### Added

- Optional TOTP secret in the two-factor config-flow step (`totp.py`, stdlib-only RFC 6238 generator): when stored, the integration answers OMV's 2FA challenge automatically on every re-login (session expiry, HA restarts), with ±30 s clock-skew tolerance (Issue #55).
- CI smoke-test workflow (`.github/workflows/smoke-test.yml`): deploys to the Pi and deterministically verifies OMV entities via the HA REST API on every PR against `main` and on `workflow_dispatch`, replacing the MCP-based check as the merge gate.

### Fixed

- 2FA accounts no longer dead-end in a reauth loop on every session expiry or HA restart when a TOTP secret is stored; without a secret, the coordinator's auth-failure message now explains that reauthenticating with a stored secret enables automatic re-logins (Issue #55).
- Reauth/reconfigure session hand-off is now keyed by the entry's `unique_id` instead of the freshly computed hostname, so multi-instance setups can no longer miss or cross their hand-offs (Issue #55).
- `async_unload_entry` now closes the previous API session after a reauth/reconfigure instead of leaking it; only the options-reload hand-off (same instance) is kept open (Issue #55).

## [2.6.1] - 2026-07-04

### Changed

- The `container_command` service now validates unmatched container references against the Docker name/id charset before passing them to OMV's compose RPC, closing a defense-in-depth gap where free-text input reached a server-side shell command unvalidated.
- Debug logs no longer include password length; only the (non-sensitive) outer-whitespace flag is kept.
- The `Kvm.doCommand` debug log now only records the command and VM name instead of the full request/response payload.
- CI's `hassfest` action is now pinned to a commit SHA instead of the mutable `@master` ref.
- CI now runs a non-blocking `pip-audit` step to surface vulnerable dependencies.
- The deploy script's sudoers guidance now recommends a scoped sudo entry for the specific commands it runs, instead of `NOPASSWD: ALL`.
- Diagnostics now redact the OMV `hostname` field, matching the existing redaction of other identifying fields.

### Fixed

- Apply-config button now awaits the `persistent_notification.dismiss` service call instead of firing it without awaiting, which produced a "coroutine was never awaited" warning during tests.

## [2.6.0] - 2026-07-03

### Added

- Official support for OpenMediaVault 8.5, including its new two-step login flow (#50).
- Two-factor authentication (2FA/TOTP) support: if your OMV account requires a verification code, the setup form now asks for it instead of rejecting the login.
- Config entries can now be reconfigured in place (Settings → Devices & Services → OMV → Reconfigure) — e.g. to switch to HTTPS or enable 2FA — instead of having to delete and re-add the integration.
- New reauthentication flow: if OMV rejects the stored credentials (e.g. 2FA was newly enabled, or the password changed), Home Assistant now offers an interactive "Reauthenticate" step instead of getting stuck with a setup error.
- Setup form now shows inline example/format hints (host, port, SSL) under each field, with German translations.
- README documents that a dedicated (non-`admin`) OMV user for this integration must be a member of the `openmediavault-admin` group.

### Changed

- README setup section now shows example values and format rules for each config field.
- Clearer "already configured" setup error, explaining that Reconfigure should be used to update an existing entry's host, port, SSL or 2FA settings.

### Fixed

- Fixed "Invalid credentials" errors during setup on OMV 8.5+ even with correct credentials, caused by its new two-step login response (#50).
- Connection issues in front of OMV (e.g. a reverse proxy or firewall) are no longer misreported as "Invalid credentials"; they now correctly show "Cannot connect to OMV".
- Reconfiguring or reauthenticating a 2FA-enabled account no longer immediately asks you to log in and enter your 2FA code a second time.
- Changing an option (scan interval, resource filters, feature flags) no longer forces a fresh login (and 2FA code) on 2FA-enabled accounts.
- Sensors no longer freeze on stale data forever if the OMV session expires while running; Home Assistant now correctly prompts you to log in again instead.

## [2.5.1] - 2026-06-17

### Added

- New options-flow setting `SMART polling interval (seconds)` that decouples SMART reads from the scan interval (defaults to the scan interval). SMART records and attributes are cached between polls and re-applied to disks every cycle, so SMART/temperature entities stay populated while disks can spin down for power saving (#41).
- New options-flow toggle `Disable SMART polling` that stops all SMART RPCs entirely; disks are then never woken by the integration, at the cost of SMART status/attribute/disk-temperature entities becoming unavailable (#41).

### Fixed

- SMART polling no longer keeps disks spinning indefinitely: the per-cycle `Smart.getList`/`getAttributes` calls (which wake disks from standby) now run only on the configurable SMART interval instead of every scan interval, restoring OMV power-saving/spin-down behaviour (#41).
- ZFS pool entities (status, scrub button, scrub-active, last-scrub/dataset/snapshot counts) no longer collide on duplicate unique IDs when a pool spans multiple disks; exactly one entity is now created per pool.

## [2.5.0] - 2026-06-17

### Fixed

- Translation strings: removed single quotes around ICU placeholders (e.g. `'{name}'` → `{name}`) so HA's `hassfest` validator no longer rejects `strings.json` and locale files.

### Added

- New GitHub Actions workflow `dependabot-auto-merge.yml` that automatically approves and squash-merges Dependabot PRs for patch and minor version bumps; major version bumps are left open for manual review.

- New diagnostic sensors `Load average (1 min)`, `Load average (5 min)`, `Load average (15 min)` on the system device, sourced from the existing `loadAverage` data already collected by the coordinator.
- New diagnostic binary sensors `Bad sectors` and `CRC errors` per disk, derived from the existing `Reallocated_Sector_Ct`/`UDMA_CRC_Error_Count` SMART attributes. Created only for SMART-eligible disks; stay unknown when the underlying SMART attribute is unavailable.
- Live RPC compatibility probe re-run against OMV8 8.3.0-1: confirmed `compose.getContainerList` field shape and documented that `Kvm.getVmList` is unavailable when the `openmediavault-kvm` plugin is not installed (`RPC service 'Kvm' not found`). Added regression tests covering both findings to `test_live_compatibility_probe.py`.
- New `switch` platform: one switch per Docker Compose container to start/stop it via `Compose.doContainerCommand`. Optimistic state with coordinator-backed sync, attached to the existing per-container device, and respects the `selected_containers`/`selected_compose_projects` filters.
- New per-container `Restart` button, calling `Compose.doContainerCommand` with `restart` and refreshing the coordinator afterwards.
- New read-only KVM virtual machine entities: a `state` sensor (with `memory`/`vcpu`/`autostart`/`uuid` attributes when available) and a `running` binary sensor, one per VM, each attached to a dedicated VM device. Selectable via the new `selected_vms` option; degrades to no entities when the `openmediavault-kvm` plugin is absent.
- Live RPC compatibility probe now covers the Tier 2 endpoints `Nut.getStats`, `Rsync.getList`, `Cron.getList` (with the required `type: ["userdefined"]` array), `zfs.listDatasets` and `zfs.getAllSnapshots` (with all four tree params), each as optional non-destructive calls, plus a regression test for the new probe coverage.
- New coordinator method `async_execute_vm_command` wrapping `Kvm.doCommand` with the full parameter set (`name`, `virttype`, port fields) required by the `openmediavault-kvm` plugin, as groundwork for VM control entities.
- New per-VM control entities: a start/stop switch (`poweron`/graceful `poweroff` via `Kvm.doCommand`) and a `Restart` button (`reboot`), attached to the existing VM device. Errors surface as translated `vm_command_failed` messages; the destructive `force` command is intentionally not exposed.
- New UPS monitoring via the `openmediavault-nut` plugin (`Nut.getStats`): `UPS battery charge`, `UPS battery runtime` and `UPS load` sensors plus a `UPS on battery` binary sensor on the hub device. The plain-string `upsc` response is parsed into a new `nut` coordinator key; entities are created only when UPS data is available, so installations without the plugin (or with the NUT service disabled) get no eternally-unknown entities.
- New rsync job entities: a diagnostic `enabled` binary sensor per job (with `type`, `mode`, `srcname`, `destname`, `schedule` and `uuid` attributes) and a `Run` button that fires `Rsync.execute` fire-and-forget (jobs can run for hours, so the background output is never polled). Jobs are fetched via `Rsync.getList` into a new `rsync` coordinator key; disabled jobs still get a run button because OMV allows manual execution.
- New opt-in cron trigger buttons: user-defined cron jobs are fetched via `Cron.getList` (with the required `type: ["userdefined"]` array) into a new `cron` coordinator key, and a `Run` button is created only for jobs explicitly selected in the new `selected_cron_jobs` option (default: none — pressing such a button runs the job's arbitrary shell command on the NAS). Execution uses `Cron.execute` fire-and-forget; the selection is an opt-in for button creation, not a data filter.
- New ZFS scrub and dataset/snapshot visibility: a `Scrub` button per pool calling `zfs.scrubPool` with the plain pool name (never the OMV8 tree id), a `scrub active` binary sensor (with `scrubstate`/`lastscrub` attributes), diagnostic `last scrub` plus `datasets`/`snapshots` count sensors per pool, and a `used` sensor per dataset (attached to the pool's device, with `mountpoint`/`pool`/`type`/`compression`/`available_gb` attributes). Datasets are fetched via `zfs.listDatasets` into a new `zfs_datasets` coordinator key (keyed by the plain dataset path) and follow the pool selection filter; snapshots are aggregated to a per-pool count only — never one entity per snapshot. Both extra RPCs are gated on pools existing, so installations without ZFS pay no additional round-trips.
- New custom Home Assistant services `omv.container_command` (start/stop/restart/pause/unpause a Docker container), `omv.compose_command` (`up -d`/`down`/`start`/`stop`/`pull` on a compose project), `omv.apply_config` (apply pending OMV configuration changes) and `omv.run_rsync_job` (fire-and-forget `Rsync.execute`). Services are registered once per HA instance from `async_setup_entry` and accept an optional `config_entry_id` (auto-resolved when exactly one OMV entry is loaded, translated `ServiceValidationError` otherwise). Container/project/job references are resolved against coordinator data by key, name or id/uuid; unknown projects/jobs raise translated validation errors, and unknown container values are passed through verbatim. Includes `services.yaml` selectors, `icons.json` service icons and full translations.
- New `Standby` button on the hub device calling `System.standby` (no parameters, mirroring the existing reboot/shutdown buttons), plus one `Wake on LAN` button per WoL-capable network interface (created only when the interface reports `wol` enabled and a MAC address). The magic packet is built and broadcast from the Home Assistant host via the new stdlib-only `wol.py` module (UDP 255.255.255.255:9, no PyPI dependency, `manifest.json` requirements stay empty) because the OMV API is down while the NAS is in standby; the button stays pressable through the coordinator's cached-data fallback. Network records now carry the interface MAC in a new `mac` field (lowercased `ether` from `Network.enumerateDevices`).

### Fixed

- `_normalize_kvm` now understands the real `Kvm.getVmList` payload of the `openmediavault-kvm` plugin (`vmname` instead of `uuid`/`name`, `mem` in bytes converted to MiB, `cpu` as vCPU count, virsh states like `shut off`). Previously every VM record from the real plugin was dropped because no `uuid`/`name` key existed. Legacy-shaped records keep working.

## [2.4.0] - 2026-06-02

### Added

- TempMon sensor support: temperature sensors configured via the `openmediavault-tempmon` plugin are automatically exposed as HA entities. Each sensor appears as a dedicated temperature entity on the OMV hub device, named after the label set in OMV. Enables correct CPU temperature readings on ARM boards (e.g. Rock5 ITX / Armbian) where OMV's built-in `CpuTemp` plugin reports 0 °C.

## [2.3.0] - 2026-05-25

### Added

- New sensor per physical disk: `SMART Status` — exposes the disk's SMART overall status (`GOOD`, `BAD_SECTOR`, `BAD_STATUS`, …) as a text sensor attached to the disk device. Created only when SMART monitoring is enabled.

### Fixed

- Fixed SMART disabled checkbox resetting on every options flow open when virtual passthrough was enabled; the checkbox now reflects the actually saved value and the coordinator enforces the virtual-passthrough dependency at runtime.
- Temperature sensors no longer show `0 °C` for disks that do not support SMART (e.g. VM passthrough disks); `0` returned by OMV is now treated as no-data and the sensor shows `unknown` instead.
- Removed the separate "Disable SMART monitoring" option — SMART failures are now handled gracefully per disk; the virtual passthrough flag alone covers the VM use case.
- Added description text to the Virtual Passthrough option explaining when and why to enable it.
- Disk temperature sensor renamed from `{disk} Temperatur` to `Temperatur` — redundant disk prefix removed since the entity is already attached to the disk device.
- SMART status exposed as a plain sensor instead of a binary sensor, showing the full status string (`GOOD`, `BAD_SECTOR`, etc.) rather than a simple on/off.
- SMART `getAttributes` is no longer attempted for RAID arrays and logical storage devices (md*, ZFS), which do not expose physical SMART attributes.
- Virtual/emulated disks (`QEMU HARDDISK`, `VMware Virtual`, `VirtualBox`) are now auto-detected by model name: no SMART Status entity is created for them and OMV's unreliable `overallstatus` value is ignored, eliminating false `BAD_STATUS` alarms on Proxmox/VMware hosts.
- Optical drives (`sr*`) are excluded from the SMART Status entity.
- Removed the Virtual Passthrough option — CPU temperature `0 °C` (reported by VMs without a hardware sensor) is now treated as no-data automatically, the same way disk temperature `0 °C` is handled. No configuration needed.

## [2.2.4] - 2026-05-20

### Added

- **Option to disable reboot required notification**: A new boolean option "Disable reboot required notification" is available in the integration's options flow (next to SMART monitoring and virtual passthrough). When enabled, the Home Assistant Repair for a pending OMV reboot is suppressed. Default is disabled (repair shows as before). Closes [#31](https://github.com/SlyBase/homeassistant-openmediavault/issues/31).

## [2.2.3] - 2026-05-20

### Added

- **Repair for pending OMV reboot**: When OMV has finished installing package updates and only a reboot is still required, the integration now raises a fixable Home Assistant Repair. Submitting the repair triggers the OMV reboot, marks the OMV system update as completed immediately in Home Assistant, and removes the repair automatically again after a manual reboot detected by the next coordinator refresh.

### Changed

- **Update card no longer shows a pending update after installation**: After OMV finishes installing updates and only a reboot remains, the Home Assistant update card now correctly shows the system as up-to-date. The reboot reminder appears exclusively as a Repair notification — no duplicate alert.

## [2.2.2] - 2026-05-19

### Added

- **Apply Configuration button**: New button entity (`button.<host>_apply_config`) that applies all pending OMV configuration changes directly from Home Assistant. The integration refreshes automatically before and after the call, and any "configuration pending" notification is dismissed on success.
- **Reboot safety check**: The Reboot button now verifies there are no unapplied configuration changes before rebooting. If pending changes exist, the reboot is blocked and the error message lists the affected OMV modules.
- **Post-update notification**: After successfully installing package updates, if configuration changes are pending, a persistent Home Assistant notification prompts you to press Apply Configuration before rebooting.

### Fixed

- **Apply Configuration button always failed on OMV 8**: A required parameter was missing in the API call, causing the button to always show an error. The button now works correctly on both OMV 7 and OMV 8.
- **Package installation incorrectly blocked when configuration was dirty**: Installing packages was unnecessarily blocked when OMV had pending configuration changes. Package installation is independent of the configuration state — the reboot guard is the correct safeguard.
- **"What's new" now shows full package details**: Pressing **What's new** on the Home Assistant update card now shows the complete list of pending packages with name, version, and — when available — a short description.
- **Configuration-related error messages are now translated**: Error messages shown when installation or reboot is blocked by pending configuration changes are now fully localized.

### Changed

- **Update card shows a compact summary**: The update card preview shows up to two package names/versions followed by a `… +N more` suffix (max 200 characters). Full details are available via **What's new**.
- **OMV HTTP 500 errors include the response body in the HA log**: When OMV returns an HTTP 500 error, the first 500 characters of the response body are now appended to the log entry, making the root cause easier to diagnose.

## [2.2.1] - 2026-05-18

### Added

- **Dark-mode brand images** (`brand/dark_icon.png`, `brand/dark_logo.png`): Added `dark_icon.png` and `dark_logo.png` to the `brand/` directory so HACS and the HA frontend can display the integration icon correctly in dark mode.

## [2.2.0] - 2026-05-12

### Added

- **OMV System Update entity** (`update.py`, `const.py`, translations): New `update` platform entity (`update.<host>_system_update`) that exposes the OMV package update status as a native Home Assistant update card. The entity reports the installed OMV version as `installed_version`; when package updates are pending, `latest_version` is set to a synthetic string (e.g. `7.7.24-7 (+3 packages)`) so HA transitions the entity state to `on`. The `release_url` points directly to the OMV update management page (`/#/system/updatemgmt/updates`) so users can open the relevant screen with a single click from the HA update card. The **Install** button mirrors the OMV web UI upgrade workflow: `Apt.update` refreshes the apt cache, then `Apt.upgrade` runs `apt-get dist-upgrade`. Both steps are tracked via `Exec.isRunning` so `async_install()` blocks until each background process finishes (or a 10-minute timeout expires per step), keeping HA's `in_progress` spinner visible for the full duration. Errors reported by OMV (e.g. non-zero exit code from apt-get) propagate as exceptions so HA can display a failure notification.
- **`release_summary` in update entity** (`update.py`, `coordinator.py`): The update entity's **More Info** card now lists every pending package with its name, new version, description, maintainer, homepage, source repository and installed size. Details are fetched from OMV via `Apt.getUpgradedList` (reads the local apt cache — no network access). Each package is rendered as a compact block and the blocks are joined by a blank line, matching the information shown in the OMV web UI update list.
- **`reboot_required` on update entity** (`update.py`): The update entity now surfaces the OMV host's pending-reboot state. The `extra_state_attributes` dict includes `reboot_required: true/false` (readable in automations and dashboards). When a reboot is pending but no further package updates are available, `latest_version` is set to `<version> (reboot required)` so the update card stays active (state `on`) until the host is rebooted. Pressing the **Install** button in this state calls `System.reboot` on OMV instead of the apt workflow — the button acts as a reboot trigger. Use the existing `button.<host>_reboot` entity as an alternative.

### Removed

- **`binary_sensor.update_available`** (`binary_sensor_types.py`): The `update_available` binary sensor (`BinarySensorDeviceClass.UPDATE`) is superseded by the new `update` platform entity. Existing instances are automatically removed from the HA entity registry on the next integration reload via `_async_cleanup_stale_registry_entries`.

## [2.1.3] - 2026-05-01

### Fixed

- **Duplicate RAID sensors** (Issue #27) (`coordinator.py`, `sensor_types.py`): Fixed a critical bug where md RAID arrays with multiple member disks (e.g., md0 composed of sda + sdb) would create duplicate sensor records. The `_normalize_raids()` function now deduplicates by RAID device name and groups all member disks under a single RAID record. New helper method `_extract_raid_device()` reliably extracts RAID device names from disk records by checking direct OMV fields, parsing descriptions, and extracting from device paths. Member disk tracking is now exposed in sensor attributes via `member_disks` field.

- **Duplicate disk sensors for md RAID arrays** (Issue #27, follow-up) (`coordinator.py`): Fixed a second cause of duplicate sensor entries where OMV 8 returns the md device `devicename` with a `/dev/` prefix (e.g. `/dev/md0` instead of `md0`). `_normalize_disks()` now normalizes the device name by stripping the `/dev/` prefix before using it as `disk_key`. `_augment_disks_with_logical_storage()` also normalizes existing `disk_key` values before deduplication, so the synthetic fallback entry is no longer created when the real md device is already in the list.

- **Connection instability and unavailable entities** (Issue #26) (`omv_api.py`, `coordinator.py`): Implemented comprehensive connection recovery with exponential backoff retry logic to handle transient connection failures introduced by OMV 8.2.10-1. The `async_call()` method now automatically retries failed requests up to 3 times with 1s, 2s, and 4s delays, and attempts session re-establishment between retries. Additionally, `_async_update_data()` now caches the last valid dataset and uses it as a fallback when API errors occur, preventing sensors from going unavailable during temporary connection glitches. This ensures entities remain available across OMV service restarts and network hiccups without requiring a manual reload of the integration.

- **Duplicate network sensors** (Issue #27 follow-up) (`coordinator.py`): Fixed "Platform omv does not generate unique IDs" errors for network TX/RX sensors caused by `Network.enumerateDevices` returning the same interface UUID more than once (observed on OMV 8 with bond/VLAN setups). `_normalize_network()` now deduplicates by UUID and logs skipped duplicates at DEBUG level.

- **Duplicate disk sensors** (`coordinator.py`): `_normalize_disks()` now deduplicates by `devicename` to guard against OMV installations that return the same physical device multiple times from `DiskMgmt.enumerateDevices`.

- **Debug diagnostics** (`coordinator.py`): Added `_LOGGER.debug()` log entries in `_normalize_network`, `_normalize_disks`, and `_normalize_raids` to help diagnose future duplicate-entity issues. Enable `custom_components.omv: debug` in `configuration.yaml` to see full deduplication traces.

- **SMART `getAttributes` log spam** (`coordinator.py`, `omv_api.py`): Disks that do not support ATA SMART attributes (e.g. NVMe drives, certain SATA controllers) caused OMV to return HTTP 500, which triggered the full 3-retry/7-second backoff loop and four log messages on every coordinator poll (every 60 s). Fixed in two layers: (1) `async_call()` now accepts a `max_retries` keyword argument, allowing callers to opt out of retries; (2) the coordinator passes `max_retries=0` for `Smart.getAttributes` and records failing device paths in `_smart_no_attributes` — those devices are silently skipped on all subsequent polls.

## [2.1.2] - 2026-04-17

### Changed

- **Dependabot assignees and ignore rules** (`.github/dependabot.yml`): Added `slydlake` as assignee for both `pip` and `github-actions` ecosystems so dependency PRs trigger notifications. Added ignore rules for `pytest`, `pytest-cov`, and `pytest-asyncio` which are transitively pinned by `pytest-homeassistant-custom-component` and must only be updated together with PHCC.
- **Missing Dependabot labels** (GitHub): Created `dependencies`, `python`, and `github-actions` labels in the repository to match the label configuration in `dependabot.yml`.

### Added

- **Dependency updates in release notes** (`.github/release.yml`, `.github/workflows/release.yml`): Replaced the custom `gh pr list` step with GitHub's native auto-generated release notes (`generateReleaseNotes`). Merged PRs are now automatically categorized by label (Features, Bug Fixes, Dependencies) via `.github/release.yml`.

## [2.1.1] - 2026-04-16

### Fixed

- **Standalone device for unmapped filesystems** (`entity.py`): Filesystems without a parent disk (e.g. mergerfs, FUSE mounts, NFS/CIFS shares) now get their own dedicated device in Home Assistant instead of being silently attached to the main OMV hub device. A new `get_filesystem_device_identifier()` and `_build_standalone_filesystem_device_info()` create a proper device with the filesystem label, type, and UUID. Disk-backed filesystems continue to map to their parent disk device as before.
- **Virtual filesystem size-based disk matching** (`coordinator.py`): Virtual and network-backed filesystems (mergerfs, NFS, CIFS, SSHFS, overlay, and any FUSE mount) are no longer incorrectly matched to a physical disk via the 8% size tolerance fallback. Previously, a mergerfs pool whose aggregated size happened to be close to a physical disk's size would be silently attached to that disk device.
- **Standalone filesystem device naming** (`entity.py`): Virtual filesystem devices now follow the same naming pattern as other devices — e.g. `Mergerfs (mergerfs_test)`, `NFS (share-name)`, `CIFS (backup)` instead of the generic `Filesystem` prefix.

## [2.1.0] - 2026-04-10

### Changed

- **Test stack upgrade to HA 2026.2** (`pyproject.toml`, `manifest.json`, `hacs.json`, `.github/dependabot.yml`): Bumped test dependencies to `pytest==9.0.0`, `pytest-asyncio==1.3.0`, `pytest-cov==7.0.0`, `pytest-homeassistant-custom-component==0.13.316` (which pulls `homeassistant==2026.2.3`), and `pycares==5.0.1` (required by `aiodns==4.0.0` bundled with HA 2026.2). The minimum supported Home Assistant version in `manifest.json` and `hacs.json` is raised to `2026.2.3`. All previous Dependabot ignore rules for `pytest`, `pytest-asyncio`, `pytest-cov`, `pytest-homeassistant-custom-component`, and `pycares` have been removed from `.github/dependabot.yml`.

### Added

- **Manifest consistency tests** (`tests/test_manifest.py`): New test module that validates `manifest.json` structure (required fields, domain, version formats) and asserts that `hacs.json` and `manifest.json` declare identical minimum Home Assistant versions — preventing silent version drift between the two files.
- **Release workflow Node-24 readiness** (`.github/workflows/release.yml`): Switched from `softprops/action-gh-release@v2` (Node 20 runtime) to `ncipollo/release-action` pinned to immutable commit `339a81892b84b4eeb0f6e744e4574d79d0d9b8dd` (`v1.21.0`, Node 24 runtime), preserving tag-based release body and asset upload behavior.
- **Dependabot PR titles** (`.github/dependabot.yml`): Removed grouped version updates for `pip` and `github-actions` because Dependabot currently formats grouped pull request titles for single-directory repos as `... group across 1 directory with N updates` and does not offer a repository-side title override. Future updates will be raised as individual pull requests again.

## [2.0.5] - 2026-03-21

### Fixed

- **CPU and memory sensors not updating** (`coordinator.py`): `_HWINFO_REFRESH_MULTIPLIER` was set to `60`, meaning CPU utilization and memory were only refreshed every 60 scan cycles. With a 10-second scan interval this resulted in updates only every ~10 minutes. The multiplier is now `1` so hwinfo refreshes on every scan cycle.
- **Memory used calculation** (`coordinator.py`): Reverted an incorrect earlier change that computed `memUsed` as `total − free`. On systems with aggressive kernel disk caching (e.g. Raspberry Pi), `memFree` is near zero while large amounts of memory are reclaimable, causing values like 93 % instead of the correct ~28 %. The integration now uses the OMV API's own `memUsed` field (`total − available`), which excludes reclaimable cache and matches what the OMV GUI displays.

## [2.0.4] - 2026-03-21

### Fixed

- **Memory usage percentage** (`coordinator.py`): `memUtilization` from the OMV API is a fraction (0–1) but was incorrectly used directly as a percentage. Multiplied by 100 so that e.g. `0.168` is now correctly displayed as `16.8 %`.
- **Memory used calculation** (`coordinator.py`): `memUsed` is now calculated as `memTotal − memFree` (consistent with `free -m` and hypervisor views like Proxmox) instead of the OMV API's `memUsed` field, which only counts application memory and excludes kernel cache/buffers.

### Added

- **"Memory total" sensor** (`sensor_types.py`, translations): New sensor showing total RAM in MB.
- **"Memory used" sensor** (`sensor_types.py`, translations): New sensor showing used RAM in MB (including kernel cache/buffers, consistent with `free -m`).

## [2.0.3] - 2026-03-19

### Build

- **GitHub Actions Node-24 migration** (`.github/workflows/ci.yml`, `.github/workflows/release.yml`): Bumped `actions/checkout` to `v6`, `actions/setup-python` to `v6`, and `codecov/codecov-action` to `v5` to remove the dependency on the deprecated Node 20 runtime. The test job now uses OIDC for Codecov on pushes and non-forked PRs; forked PRs remain on the tokenless path due to known GitHub and Codecov limitations.
- **Release automation** (`.github/workflows/ci.yml`, `.github/workflows/release.yml`): Version tags such as `v2.0.4` now also trigger CI. The CI calls the release workflow as a reusable workflow only when `lint`, `test`, and `hacs` all pass. The release workflow normalises the provided tag, checks out exactly that tag, and publishes the ZIP asset deterministically for the same release tag instead of relying on the event ref of a manual or UI-triggered run.
- **Release notes from changelog** (`.github/workflows/release.yml`, `CHANGELOG.md`): The release workflow now extracts the full section for the published version directly from `CHANGELOG.md` and passes it via `body_path` to the GitHub Release. If the version section is missing the workflow fails explicitly so no release is published with empty or generic notes.
- **Dependabot** (`.github/dependabot.yml`): New configuration for automated dependency-update PRs. Python packages are grouped into `test-dependencies` and `dev-tools`, GitHub Actions into `github-actions`. Weekly schedule on Mondays at 09:00 Europe/Berlin with `open-pull-requests-limit: 5`. No auto-merge — PRs must be merged manually.
- **Dependabot compatibility guardrails** (`.github/dependabot.yml`): Incompatible jumps to `pytest>=9`, `pytest-asyncio>=1`, `pytest-cov>=7`, `pytest-homeassistant-custom-component>=0.13.247`, and `pycares>=5` are ignored until a later Home Assistant upgrade. The repository therefore stays on the validated HA-2025.5 / PHCC-0.13.246 combination.
- **Platform baseline** (`pyproject.toml`, `.github/workflows/ci.yml`, `custom_components/omv/manifest.json`, `hacs.json`): Minimum versions raised to Python `>=3.13.2` and Home Assistant `>=2025.5.0`. The test stack now follows the stable Home Assistant 2025.5 line with `pytest-homeassistant-custom-component==0.13.246`, `homeassistant==2025.5.3`, `pytest==8.3.5`, `pytest-asyncio==0.26.0`, `pytest-cov==6.0.0`, and `pycares==4.11.0`.
- **Test bootstrap compatibility** (`pyproject.toml`): `pycares==4.11.0` pinned directly because `homeassistant==2025.5.3` currently pulls `aiodns==3.4.0`, and that combination fails at pytest plugin import under Python 3.13 with `pycares 5.x`.
- **Packaging** (`pyproject.toml`): Added setuptools build configuration so that `pip install -e ".[test]"` no longer fails due to accidental flat-layout autodiscovery of `reports` and `custom_components`.

### Fixed

- **aiohttp graceful shutdown** (`custom_components/omv/omv_api.py`): `OMVAPI.async_close()` now awaits one event-loop tick via `await asyncio.sleep(0)` after `await session.close()` so that aiohttp can run its deferred transport-cleanup callbacks while the loop is still active. This reduces platform- and version-dependent teardown errors involving `_run_safe_shutdown_loop` and makes shutdown more robust without relying solely on newer test pins.

### Security

- **CI hardening** (`.github/workflows/ci.yml`): Replaced `hacs/action@main` with the immutable release commit `d556e736723344f83838d08488c983a15381059a` of HACS action `22.5.0`. A mutable `main` ref allows supply-chain attacks where compromised upstream code can be executed in CI; the previously tested ref `hacs/action@v2` does not exist in the upstream repository (OWASP A01/A08).

## [2.0.2] - 2026-03-18

### Fixed

- **Docker container icon** (`sensor_types.py`): Reverted `docker_container_not_running` icon to `mdi:docker` — `mdi:docker-off` does not exist in the Material Design Icons set and caused missing icons in the HA frontend.
- **Lint** (`diagnostics.py`): Removed spurious extra whitespace before an inline comment (Ruff E262).
- **HACS manifest** (`manifest.json`): Added required `issue_tracker` field to pass HACS integration manifest validation (previously caused 2/8 checks to fail).
- **Lingering aiohttp thread in tests** (`omv_api.py`): Removed the manually managed `TCPConnector` instance. `ClientSession` now creates and owns its default connector so that session and connector are closed atomically via a single `await session.close()` call, preventing aiohttp from spawning a `_run_safe_shutdown_loop` background thread during pytest teardown. SSL options previously set on the connector are now passed per-request via the `ssl=` parameter.

### Changed

- **HACS Default** (`info.md`): Badge updated from *HACS Custom* to *HACS Default* following acceptance into the HACS Default Store.
- **readme** (`readme.md`): Changed header image of OMV logo and added a info

### Internal

- **pytest config** (`pyproject.toml`): Set `asyncio_default_fixture_loop_scope = "function"` to silence the `pytest-asyncio` deprecation warning about the unset fixture loop scope.

## [2.0.1] - 2026-03-18

### Security

- **Path traversal mitigation** (`coordinator.py`): Background-task filenames returned by the OMV server are now validated via `_sanitize_background_path()`. Paths containing `..` segments are rejected with a warning log, preventing a compromised or malicious OMV instance from injecting traversal sequences (e.g. `../../etc/shadow`) into `Exec.getOutput` calls (OWASP A01/A03).
- **Diagnostics data redaction** (`diagnostics.py`): The `TO_REDACT` set now additionally covers `serialnumber`, `address`, `netmask`, `gateway`, `macaddress`, and `mac` to prevent hardware identifiers and network topology details from being included in unredacted HA diagnostics exports.
- **Assert replaced by explicit guard** (`coordinator.py`): `assert last_error is not None` in `async_execute_compose_command` was replaced by an explicit `if`-check that raises `OMVApiError`. Python's optimised mode (`-O`) silently strips `assert` statements, which would have caused an unhandled `UnboundLocalError` in production deployments.

## [2.0.0] - 2026-03-17

### Added


- Complete async rewrite of the OMV integration under the new domain omv
- aiohttp based JSON-RPC client with session reauthentication
- DataUpdateCoordinator based polling architecture
- Button entities for reboot and shutdown
- Optional ZFS pool monitoring
- Automated tests for API, config flow, coordinator, sensors, binary sensors, and buttons
- Per-resource device modeling for disks, RAIDs, filesystems, and ZFS pools instead of exposing storage only on the OMV hub
- Options flow selectors for disks, filesystems, services, network interfaces, RAIDs, and ZFS pools
- Virtual passthrough option for hypervisor-backed disks that disables SMART polling and temperature entities
- Disk capacity sensors for total, used, free, and percentage values in decimal GB units
- Filesystem capacity sensors for total, used, free, and percentage values in decimal GB units
- Dedicated Docker container summary sensors for total, running, and not-running containers
- Dedicated Docker container devices with per-container state, status, created, and started sensors plus optional Compose project grouping and selection
- RAID health reporting and RAID level metadata on RAID-backed devices and entities
- Localized dynamic entity names that follow the active Home Assistant language for disks, filesystems, networks, RAIDs, ZFS pools, and services
- OMV8-aware ZFS storage mapping that can attach pool-style filesystems and ZFS pools to their backing disk devices via mountpoint and size correlation
- Expanded automated coverage for resource selection, storage mapping, passthrough handling, and device naming
- SMART `getAttributes` is no longer called for hotpluggable (USB/removable) disks, preventing spurious API errors on OMV 7 setups with USB storage attached
- Memory usage sensor now prefers the `memUtilization` field delivered directly by the OMV API and falls back to the calculated `memUsed / memTotal` ratio only when the field is absent


### Changed

- The integration domain changed from openmediavault to omv
- Filesystems and ZFS pools now attach to the most specific storage device when a matching disk or logical device can be identified
- RAID and logical md devices are now synthesized from filesystem metadata when OMV does not expose them as standalone disks
- Disk device names and metadata are now clearer for both physical disks and logical RAID devices in the Home Assistant device registry
- Hub sensors now expose richer hardware metadata such as CPU model and kernel version
- Entity icons were added or refined across system, storage, service, binary sensor, and button entities
- Entity updates now use CoordinatorEntity patterns
- Project validation now runs through pyproject.toml, Ruff, and pytest
- The config flow validates OMV connectivity asynchronously

### Removed
- Synchronous requests based transport
- Legacy controller, parser, helper, and dispatcher entity update model
- Cookie persistence on disk