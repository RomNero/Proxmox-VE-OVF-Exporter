# Proxmox VE OVF Exporter

![Version](https://img.shields.io/badge/version-1.0.1-blue)
![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![Proxmox](https://img.shields.io/badge/Proxmox-VE-E57000?logo=proxmox&logoColor=white)

A lightweight Python tool to export Proxmox VE virtual machines and their attached disks as **OVF packages or OVA archives** for offline migration to other virtualization platforms.

## Features

- Interactive terminal wizard and CLI automation
- OVF and OVA export with multiple virtual disks
- RAW, QCOW2 and VMDK to stream-optimized VMDK conversion
- Automatic storage, disk format and capacity detection
- CPU, RAM, BIOS/UEFI and boot disk configuration
- Network mapping and optional MAC address preservation
- SHA-256 manifest and optional disk content verification
- Dry-run mode, progress display and error cleanup
- No external Python dependencies

## Requirements

- Proxmox VE host with root access
- Python 3.9 or newer
- `qm`, `pvesm` and `qemu-img`
- A powered-off x86_64 virtual machine and sufficient free storage

## Quick Start

Copy `pve-ovf-export.py` to your Proxmox host and run:

```bash
chmod +x pve-ovf-export.py
./pve-ovf-export.py
```

The wizard guides you through VM selection, export settings and confirmation.

## CLI Examples

```bash
# Export a VM as OVF (default format)
./pve-ovf-export.py --vmid 100 --output /mnt/export --yes

# Export a VM as a single OVA archive
./pve-ovf-export.py --vmid 100 --output /mnt/export --format ova --yes

# Preview the export without writing files
./pve-ovf-export.py --vmid 100 --dry-run

# Export and verify the converted disk contents
./pve-ovf-export.py --vmid 100 --output /mnt/export --verify --yes

# Select a boot disk, use a SATA controller and preserve MAC addresses
./pve-ovf-export.py --vmid 100 --boot-disk scsi0 --controller sata --keep-mac --yes

# Use a custom OVF hardware family and network adapter model
./pve-ovf-export.py --vmid 100 --vmx vmx-19 --nic-model Vmxnet3 --yes

# Show all available options or the current version
./pve-ovf-export.py --help
./pve-ovf-export.py --version
```

## Available Parameters

| Parameter | Description | Default |
| --- | --- | --- |
| `--vmid <ID>` | Select a VM on the local Proxmox node. | Interactive wizard |
| `--output <PATH>` | Parent directory for exported files. | `/var/lib/vz/export` |
| `--format {ovf,ova}` | Export separate OVF/VMDK/MF files or a single OVA archive. | `ovf` |
| `--boot-disk <DISK>` | Select the system disk, e.g. `scsi0`, `sata0` or `virtio0`. | Auto-detected if possible |
| `--controller {auto,scsi,sata,ide}` | Select the OVF disk controller for all exported disks. | `auto` |
| `--nic-model {E1000,Vmxnet3}` | Select the OVF network adapter model. | `E1000` |
| `--vmx <VERSION>` | Set the VMware-style OVF hardware family, e.g. `vmx-19`. | `vmx-19` |
| `--keep-mac` | Include the original MAC addresses in the OVF descriptor. | Off |
| `--verify` | Compare source and converted disk contents using `qemu-img compare`. | Off |
| `--dry-run` | Inspect the VM and preview the export plan without writing files. | Off |
| `--yes` | Skip final export confirmation; requires `--vmid`. | Off |
| `-h`, `--help` | Display command-line help and exit. | — |
| `--version` | Display the script version and exit. | — |

> **Automation:** Non-interactive execution requires `--vmid` together with `--yes` or `--dry-run`. If the boot disk cannot be detected, specify `--boot-disk` explicitly.
>
> **Compatibility:** With `--controller auto`, the controller is selected based on the boot disk (SATA, IDE or SCSI). All disks use the selected OVF controller. Check that the target platform and guest OS support the selected controller, NIC model and hardware family. Use `--keep-mac` only when duplicate MAC addresses will not cause conflicts.

## Export Structure

```text
ubuntu-server-100/
├── ubuntu-server-100.ovf
├── ubuntu-server-100.mf
├── ubuntu-server-100-disk01.vmdk
└── ubuntu-server-100-disk02.vmdk
```

OVA mode packages these files into a single `.ova` archive. The default output directory is `/var/lib/vz/export`.

## Important Notes

The source VM is not modified or locked by the tool. Keep it stopped and prevent HA or automatic restarts throughout the export. Snapshots, TPM state, EFI variables and passthrough devices are not migrated. Verify boot mode, storage and network drivers on the target platform. Import compatibility depends on the target hypervisor and has not been validated across platforms.

## Author & Credits

**RomNero** · IT, Linux & Virtualization

[YouTube – RomNero](https://www.youtube.com/@RomNero)

Inspired by the original [Proxmox-OVA-Export](https://github.com/FikesMedia/Proxmox-OVA-Export) Bash script by FikesMedia.
