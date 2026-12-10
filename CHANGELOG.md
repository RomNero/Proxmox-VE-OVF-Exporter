# Changelog

## [1.0.3] - 2026-12-10

### Added
- Automatic temporary activation of eligible inactive local LVM and LVM-Thin VM volumes.
- Storage configuration, LV ownership, thin pool and UUID validation.
- Restoration of the original inactive state after success, cancellation and handled failures.
- `--activate-dry-run` for full metadata inspection and `--no-activate` to disable activation.
- Local exporter-only per-VM locking to prevent overlapping exports.

### Fixed
- Export failure when `pvesm path` resolves an inactive LVM volume whose device node does not exist.
- Storage cleanup diagnostics; previously active and in-use volumes are not deactivated by cleanup.

### Notes
- Normal dry runs do not activate inactive LVs; their capacity is provisional until inspected.
- No automatic activation for shared LVM or other unavailable storage backends. Keep the VM stopped and prevent concurrent changes.
