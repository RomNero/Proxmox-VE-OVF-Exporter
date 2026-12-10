#!/usr/bin/env python3
"""Proxmox VE VM Exporter - OVF / OVA

Project: RomNero
YouTube: https://www.youtube.com/@RomNero

Export Proxmox VE virtual machines and their attached disks as portable
OVF packages or OVA archives for offline migration to other platforms.
Includes an interactive terminal wizard and a command-line interface.
Uses only the Python standard library and Proxmox/QEMU commands.
Does not start, stop, lock, or change the source VM.

Inspired by the original ovaexport Bash script by FikesMedia.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

VERSION = "1.0.1"
PROJECT = "RomNero"
YOUTUBE = "https://www.youtube.com/@RomNero"
DEFAULT_OUTPUT = "/var/lib/vz/export"
GIB = 1024 ** 3
OVF = "http://schemas.dmtf.org/ovf/envelope/1"
CIM = "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/"
VMW = "http://www.vmware.com/schema/ovf"
VMDK = "http://www.vmware.com/interfaces/specifications/vmdk.html#streamOptimized"
DISK_KEY = re.compile(r"(ide|sata|scsi|virtio)(\d+)$")
NIC_KEY = re.compile(r"net(\d+)$")
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
# PVE only exposes a broad OS family, not the actual Linux distribution.
# New Windows versions use the nearest available CIM family + VMware OS ID.
OS_MAP = {
    "l24": (98, "other24xLinux64Guest", "Linux 2.4 (64-bit)"),
    "l26": (101, "otherLinux64Guest", "Linux (64-bit)"),
    "wxp": (71, "winXPPro64Guest", "Windows XP (64-bit)"),
    "w2k": (58, "win2000ProGuest", "Windows 2000"),
    "w2k3": (70, "winNetEnterprise64Guest", "Windows Server 2003"),
    "w2k8": (77, "winLonghorn64Guest", "Windows Server 2008"),
    "wvista": (74, "winVista64Guest", "Windows Vista"),
    "win7": (105, "windows7_64Guest", "Windows 7"),
    "win8": (114, "windows8_64Guest", "Windows 8"),
    "win10": (120, "windows9_64Guest", "Windows 10"),
    "win11": (120, "windows11_64Guest", "Windows 11"),
    "w2k12": (112, "windows8Server64Guest", "Windows Server 2012"),
    "w2k16": (116, "windows9Server64Guest", "Windows Server 2016"),
    "w2k19": (116, "windows2019srv_64Guest", "Windows Server 2019"),
    "w2k22": (116, "windows2019srvNext_64Guest", "Windows Server 2022"),
    "solaris": (81, "solaris11_64Guest", "Solaris (64-bit)"),
    "other": (102, "otherGuest64", "Other (64-bit)"),
}


class ExportError(Exception):
    pass


@dataclass
class Disk:
    key: str
    volume: str
    source: str = ""
    fmt: str = ""
    capacity: int = 0
    filename: str = ""
    filesize: int = 0


@dataclass
class Nic:
    key: str
    model: str
    network: str
    mac: str
    disconnected: bool


def run(*args, live=False):
    result = subprocess.run([str(x) for x in args], check=False, text=True,
                            stdout=None if live else subprocess.PIPE,
                            stderr=None if live else subprocess.PIPE)
    if result.returncode:
        details = (result.stderr or "").strip()
        raise ExportError(f"{args[0]} failed (exit {result.returncode}): {details}")
    return (result.stdout or "").strip()


def prompt(label, default=None, choices=None):
    while True:
        value = input(f"{label}{f' [{default}]' if default is not None else ''}: ").strip()
        value = value or default
        if value is not None and (choices is None or value in choices):
            return value
        print("Please enter a valid value.")


def confirm(label, default=False):
    return prompt(label + " (y/n)", "y" if default else "n", ("y", "n")) == "y"


def section(number, title):
    print(f"\n[{number}] {title}\n" + "-" * 64, flush=True)


def gib(size):
    return f"{size / GIB:,.2f} GiB"


def parse_config(text):
    return dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)


def config(vmid):
    return parse_config(run("qm", "config", vmid, "--current", "1"))


def ensure_stopped(vmid, expected=None):
    if run("qm", "status", vmid) != "status: stopped":
        raise ExportError(f"VM {vmid} must be fully stopped. Shut it down manually first.")
    current = config(vmid)
    if current.get("lock"):
        raise ExportError(f"VM {vmid} is locked ({current['lock']}).")
    if current.get("vmstate"):
        raise ExportError("Saved VM state detected; resume and shut down the guest cleanly first.")
    if expected is not None and current != expected:
        raise ExportError("Source VM configuration changed during export.")
    return current


def select_vm():
    listing = run("qm", "list")
    print(listing)
    ids = {line.split()[0] for line in listing.splitlines()
           if line.split() and line.split()[0].isdigit()}
    if not ids:
        raise ExportError("No QEMU VMs found on this node.")
    return int(prompt("Select VMID", choices=ids))


def options(value):
    return dict(part.split("=", 1) for part in value.split(",") if "=" in part)


def collect_devices(cfg):
    disks, nics, warnings = [], [], []
    for key, value in cfg.items():
        if DISK_KEY.fullmatch(key):
            parts = value.split(",")
            volume = parts[0].removeprefix("file=")
            opts = options(value)
            if volume == "none" or opts.get("media") == "cdrom" or re.search(r"(?:^|[:/])(?:vm-\d+-cloudinit(?:\.[^/]+)?|cloudinit)$", volume):
                warnings.append(f"{key}: CD-ROM/Cloud-Init/empty device omitted")
                continue
            if not volume or volume.startswith("/") or ":" not in volume:
                raise ExportError(f"{key}: unsupported direct/passthrough disk ({volume}).")
            disks.append(Disk(key, volume))
        elif NIC_KEY.fullmatch(key):
            opts = options(value)
            first = value.split(",")[0].split("=", 1)
            model = first[0]
            mac = first[1] if len(first) == 2 and MAC.fullmatch(first[1]) else ""
            network = opts.get("bridge", "VM Network")
            if "tag" in opts:
                network += f"-vlan{opts['tag']}"
            if "trunks" in opts:
                warnings.append(f"{key}: VLAN trunk must be configured on target")
            nics.append(Nic(key, model, network, mac, opts.get("link_down") == "1"))
        elif re.fullmatch(r"(?:efidisk|tpmstate|unused|hostpci|usb|serial|parallel|virtiofs)\d+", key):
            warnings.append(f"{key}: not exported; check target configuration")
    if "args" in cfg:
        raise ExportError("Custom QEMU args detected. Manual migration review required.")
    if not disks:
        raise ExportError("No attached exportable disks found.")
    disks.sort(key=lambda d: (DISK_KEY.fullmatch(d.key)[1], int(DISK_KEY.fullmatch(d.key)[2])))
    nics.sort(key=lambda n: int(NIC_KEY.fullmatch(n.key)[1]))
    if any(n.disconnected for n in nics):
        warnings.append("Disconnected NIC(s) present; verify link state after import")
    if any(k.startswith("tpmstate") for k in cfg):
        warnings.append("TPM state is NOT migrated. Secure BitLocker/recovery keys before export.")
    if cfg.get("bios") == "ovmf":
        warnings.append("UEFI mode is exported; EFI variables, Secure Boot keys and NVRAM are not.")
    return disks, nics, warnings


def order_disks(disks, cfg, boot_disk, interactive):
    keys = [d.key for d in disks]
    order = cfg.get("boot", "").removeprefix("order=").split(";")
    detected = next((key for key in order if key in keys), None)
    if not detected and cfg.get("bootdisk") in keys:
        detected = cfg["bootdisk"]
    if not detected and len(keys) == 1:
        detected = keys[0]
    if not boot_disk and interactive and len(keys) > 1:
        print("Attached disks: " + ", ".join(keys))
        boot_disk = prompt("System / boot disk", detected, keys)
    boot_disk = boot_disk or detected
    if boot_disk not in keys:
        raise ExportError("Cannot determine system disk; specify --boot-disk " + "|".join(keys))
    # First reference, first DiskSection entry, first attached disk = system disk.
    return sorted(disks, key=lambda d: (d.key != boot_disk, keys.index(d.key)))


def inspect_disk(disk):
    disk.source = run("pvesm", "path", disk.volume)
    if not disk.source or "\n" in disk.source:
        raise ExportError(f"{disk.key}: invalid storage path")
    if not (disk.source.startswith("/") or disk.source.startswith("rbd:")):
        raise ExportError(f"{disk.key}: unsupported storage path: {disk.source}")
    # RBD is a block protocol, not an image format. Explicitly read raw for RBD
    # and block devices; detect the container for normal image files.
    args = ["qemu-img", "info", "--output=json"]
    if disk.source.startswith("rbd:") or Path(disk.source).is_block_device():
        args += ["-f", "raw"]
    elif Path(disk.source).suffix in (".raw", ".qcow2", ".vmdk"):
        args += ["-f", Path(disk.source).suffix[1:]]
    info = json.loads(run(*args, disk.source))
    disk.fmt = info["format"]
    disk.capacity = int(info["virtual-size"])
    if disk.fmt not in ("raw", "qcow2", "vmdk") or disk.capacity <= 0:
        raise ExportError(f"{disk.key}: unsupported format or size ({disk.fmt})")
    if info.get("encrypted") or info.get("format-specific", {}).get("data", {}).get("encrypt"):
        raise ExportError(f"{disk.key}: encrypted image requires manual migration")


def add(parent, tag, content=None, **attrs):
    elem = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    if content is not None:
        elem.text = str(content)
    return elem


def item(hardware, **fields):
    elem = add(hardware, "Item")
    # CIM schema element order is alphabetical.
    for key, value in sorted(fields.items()):
        if value is not None:
            add(elem, "rasd:" + key, value)
    return elem


def vmw_config(parent, key, value):
    add(parent, "vmw:Config", **{"ovf:required": "false", "vmw:key": key, "vmw:value": value})


def write_ovf(path, name, cfg, disks, nics, controller, keep_mac, nic_model, vmx):
    root = ET.Element("Envelope", {
        "xmlns": OVF, "xmlns:ovf": OVF, "xmlns:rasd": CIM + "CIM_ResourceAllocationSettingData",
        "xmlns:vssd": CIM + "CIM_VirtualSystemSettingData", "xmlns:vmw": VMW,
        "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance", "xml:lang": "en-US",
    })
    refs = add(root, "References")
    for i, d in enumerate(disks, 1):
        add(refs, "File", **{"ovf:id": f"file{i}", "ovf:href": d.filename, "ovf:size": d.filesize})
    ds = add(root, "DiskSection")
    add(ds, "Info", "Virtual disk information")
    for i, d in enumerate(disks, 1):
        add(ds, "Disk", **{"ovf:diskId": f"vmdisk{i}", "ovf:fileRef": f"file{i}",
                          "ovf:capacity": d.capacity, "ovf:capacityAllocationUnits": "byte",
                          "ovf:populatedSize": min(d.filesize, d.capacity), "ovf:format": VMDK})
    if nics:
        ns = add(root, "NetworkSection")
        add(ns, "Info", "Logical source networks; map to target networks during import")
        for network in dict.fromkeys(n.network for n in nics):
            add(add(ns, "Network", **{"ovf:name": network}), "Description", network)
    vs = add(root, "VirtualSystem", **{"ovf:id": name})
    add(vs, "Info", "Virtual machine exported from Proxmox VE")
    add(vs, "Name", name)
    osid, osname, description = OS_MAP.get(cfg.get("ostype"), OS_MAP["other"])
    os_section = add(vs, "OperatingSystemSection", **{"ovf:id": osid, "vmw:osType": osname})
    add(os_section, "Info", "Guest operating system")
    add(os_section, "Description", description)
    hw = add(vs, "VirtualHardwareSection")
    add(hw, "Info", "Virtual hardware requirements")
    system = add(hw, "System")
    add(system, "vssd:ElementName", "Virtual Hardware Family")
    add(system, "vssd:InstanceID", 0)
    add(system, "vssd:VirtualSystemIdentifier", name)
    add(system, "vssd:VirtualSystemType", vmx)
    cores, sockets, memory = (int(cfg.get(k, default)) for k, default in
                              (("cores", 1), ("sockets", 1), ("memory", 512)))
    cpus = int(cfg.get("vcpus", cores * sockets))
    cpus = cpus if cpus > 0 else cores * sockets
    cores_per_socket = cores if cpus % cores == 0 else 1
    cpu = item(hw, InstanceID=1, ResourceType=3, VirtualQuantity=cpus,
               AllocationUnits="hertz * 10^6", ElementName=f"{cpus} virtual CPU(s)")
    add(cpu, "vmw:CoresPerSocket", cores_per_socket, **{"ovf:required": "false"})
    item(hw, InstanceID=2, ResourceType=4, VirtualQuantity=memory,
         AllocationUnits="byte * 2^20", ElementName=f"{memory} MiB RAM")
    # Use one controller family for all disks, preserving the selected boot disk
    # at slot 0. No VMware PVSCSI assumption for VirtIO guests.
    types = {"scsi": (6, "lsilogicsas", [x for x in range(16) if x != 7], 4),
             "sata": (20, "vmware.sata.ahci", list(range(30)), 4),
             "ide": (5, "PIIX4", [0, 1], 2)}
    rtype, subtype, slots, max_controllers = types[controller]
    needed = (len(disks) + len(slots) - 1) // len(slots)
    if needed > max_controllers:
        raise ExportError(f"Too many disks for {controller} controllers")
    for index in range(needed):
        item(hw, InstanceID=10 + index, ResourceType=rtype, ResourceSubType=subtype,
             Address=index, ElementName=f"{controller.upper()} controller {index}")
    for i, d in enumerate(disks):
        parent, slot = divmod(i, len(slots))
        item(hw, InstanceID=100 + i, ResourceType=17, Parent=10 + parent,
             AddressOnParent=slots[slot], HostResource=f"ovf:/disk/vmdisk{i + 1}",
             ElementName=f"{'System' if i == 0 else 'Data'} disk ({d.key})")
    for i, nic in enumerate(nics):
        item(hw, InstanceID=1000 + i, ResourceType=10, ResourceSubType=nic_model,
             ElementName=f"Network adapter {i + 1}", Connection=nic.network,
             AutomaticAllocation="false" if nic.disconnected else "true", AddressOnParent=i,
             Address=nic.mac if keep_mac and nic.mac else None)
    vmw_config(hw, "firmware", "efi" if cfg.get("bios") == "ovmf" else "bios")
    ET.indent(root, space="  ")
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)
    ET.parse(path)  # well-formedness check, not full OVF schema validation


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def write_manifest(path, files):
    with path.open("w", encoding="ascii", newline="\n") as manifest:
        for f in files:
            print(f"  SHA256: {f.name}", flush=True)
            manifest.write(f"SHA256({f.name}) = {digest(f)}\n")


def exists(path):
    return os.path.lexists(path)


def choose_controller(value, boot_disk):
    if value != "auto":
        return value
    return "sata" if boot_disk.startswith("sata") else "ide" if boot_disk.startswith("ide") else "scsi"


def export(args, cfg, name, disks, nics, output, controller):
    start = time.monotonic()
    output.parent.mkdir(parents=True, exist_ok=True)
    if exists(output):
        raise ExportError(f"Output already exists: {output}")
    # Temporary directory is on the destination filesystem, never in /tmp.
    with tempfile.TemporaryDirectory(prefix=f".{name}-", dir=output.parent) as temp:
        staging = Path(temp)
        package = staging / "package"
        package.mkdir(mode=0o700)
        section(4, "Disk conversion")
        for i, d in enumerate(disks, 1):
            ensure_stopped(args.vmid, cfg)
            d.filename = f"{name}-disk{i:02d}.vmdk"
            target = package / d.filename
            print(f"\n[{i}/{len(disks)}] {d.key} ({gib(d.capacity)}) -> {d.filename}", flush=True)
            run("qemu-img", "convert", "-p", "-f", d.fmt, "-O", "vmdk", "-o",
                "subformat=streamOptimized", d.source, target, live=True)
            ensure_stopped(args.vmid, cfg)
            info = json.loads(run("qemu-img", "info", "--output=json", "-f", "vmdk", target))
            if info.get("virtual-size") != d.capacity or info.get("format") != "vmdk":
                raise ExportError(f"Converted disk has unexpected format/capacity: {d.key}")
            if args.verify:
                print("  Comparing guest-visible disk contents...", flush=True)
                run("qemu-img", "compare", "-p", "-f", d.fmt, "-F", "vmdk", d.source, target, live=True)
                ensure_stopped(args.vmid, cfg)
            d.filesize = target.stat().st_size
            print(f"  Done: {gib(d.filesize)}", flush=True)
        section(5, "OVF descriptor and manifest")
        descriptor = package / f"{name}.ovf"
        manifest = package / f"{name}.mf"
        write_ovf(descriptor, cfg.get("name", name), cfg, disks, nics, controller,
                  args.keep_mac, args.nic_model, args.vmx)
        images = [package / d.filename for d in disks]
        write_manifest(manifest, [descriptor, *images])
        if args.format == "ova":
            section(6, "OVA packaging")
            required = sum(f.stat().st_size for f in [descriptor, manifest, *images])
            if shutil.disk_usage(staging).free < required + 1024 * 1024:
                raise ExportError("Not enough additional free space to create OVA archive")
            final = staging / "archive"
            final.mkdir(mode=0o700)
            with tarfile.open(final / f"{name}.ova", "w", format=tarfile.GNU_FORMAT) as archive:
                for f in [descriptor, manifest, *images]:
                    archive.add(f, arcname=f.name, recursive=False)
        else:
            final = package
        ensure_stopped(args.vmid, cfg)
        if exists(output):
            raise ExportError(f"Output already exists: {output}")
        final.rename(output)
    section("OK", "Export completed")
    for path in sorted(output.iterdir()):
        print(f"  {path.name:<50} {gib(path.stat().st_size)}")
    print(f"\nLocation: {output}\nDuration: {(time.monotonic() - start) / 60:.1f} minutes")
    print("Source VM was not modified. Keep it stopped until cutover is verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vmid", type=int, help="VMID on this node; omit for terminal wizard")
    parser.add_argument("--output", type=Path, help=f"Parent directory (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--format", choices=("ovf", "ova"), default="ovf", help="Default: separate OVF/VMDK/MF files")
    parser.add_argument("--boot-disk", help="System disk, e.g. scsi0")
    parser.add_argument("--controller", choices=("auto", "scsi", "sata", "ide"), default="auto")
    parser.add_argument("--nic-model", choices=("E1000", "Vmxnet3"), default="E1000")
    parser.add_argument("--vmx", default="vmx-19", help="VMware-style OVF hardware family")
    parser.add_argument("--keep-mac", action="store_true", help="Include original MAC addresses in descriptor")
    parser.add_argument("--verify", action="store_true", help="Compare original and converted disk contents (slower)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect VM and plan; do not write export files")
    parser.add_argument("--yes", action="store_true", help="Skip final confirmation; requires explicit VMID")
    parser.add_argument("--version", action="version", version=f"Proxmox VE VM Exporter {VERSION} | {PROJECT}")
    args = parser.parse_args()
    if not re.fullmatch(r"vmx-\d+", args.vmx):
        parser.error("--vmx must be in vmx-N format")
    if args.vmid is not None and args.vmid <= 0:
        parser.error("VMID must be positive")
    if args.yes and args.vmid is None:
        parser.error("--yes requires --vmid")
    if not sys.stdin.isatty() and (args.vmid is None or not (args.yes or args.dry_run)):
        parser.error("Non-interactive mode requires --vmid and --yes or --dry-run")
    if os.geteuid() != 0:
        raise ExportError("Run as root on the Proxmox node hosting the VM.")
    for cmd in ("qm", "pvesm", "qemu-img"):
        if not shutil.which(cmd):
            raise ExportError(f"Required command missing: {cmd}")
    wizard = args.vmid is None
    print("\n" + "=" * 64)
    print(f"  PROXMOX VE VM EXPORTER  v{VERSION}")
    print("  OVF / OVA  |  Virtual Machine & Disk Export")
    print("-" * 64)
    print(f"  Project : {PROJECT}")
    print(f"  YouTube : {YOUTUBE}")
    print("=" * 64)
    section(1, "Select source VM")
    if wizard:
        args.vmid = select_vm()
    cfg = ensure_stopped(args.vmid)
    if cfg.get("template") == "1":
        raise ExportError("VM templates are not supported; create a VM clone first.")
    if cfg.get("arch", "x86_64") != "x86_64":
        raise ExportError("Only x86_64 guests are supported")
    if cfg.get("bios", "seabios") not in ("seabios", "ovmf"):
        raise ExportError("Unknown firmware type")
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", cfg.get("name", f"vm-{args.vmid}")).strip(".")[:60] or "vm"
    name = f"{name}-{args.vmid}"
    disks, nics, warnings = collect_devices(cfg)
    if cfg != parse_config(run("qm", "config", args.vmid)):
        warnings.append("Pending config changes detected; current config is used")
    if wizard:
        section(2, "Export options")
        args.output = Path(prompt("Output parent directory", str(args.output or DEFAULT_OUTPUT)))
        args.format = prompt("Export format (ovf / ova)", args.format, ("ovf", "ova"))
        args.verify = confirm("Compare source and destination disk content", args.verify)
        args.keep_mac = confirm("Include source MAC addresses", args.keep_mac)
    disks = order_disks(disks, cfg, args.boot_disk, wizard)
    controller = choose_controller(args.controller, disks[0].key)
    if wizard:
        controller = prompt("OVF controller (scsi / sata / ide)", controller, ("scsi", "sata", "ide"))
    if len(disks) > {"scsi": 60, "sata": 120, "ide": 4}[controller]:
        raise ExportError(f"Too many disks for {controller}; choose another controller")
    output = (args.output or Path(DEFAULT_OUTPUT)).expanduser().resolve() / name
    if exists(output):
        raise ExportError(f"Output already exists: {output}")
    for d in disks:
        inspect_disk(d)
    ensure_stopped(args.vmid, cfg)
    section(3, "Review export plan")
    cores, sockets = int(cfg.get("cores", 1)), int(cfg.get("sockets", 1))
    cpus = int(cfg.get("vcpus", 0)) or cores * sockets
    print(f"  VM              : {cfg.get('name', name)} ({args.vmid})")
    print(f"  Status          : stopped\n  CPU / memory    : {cpus} vCPU / {cfg.get('memory', '512')} MiB")
    print(f"  Firmware / OS   : {cfg.get('bios', 'seabios')} / {cfg.get('ostype', 'other')}")
    print(f"  Export          : {args.format.upper()} ({controller.upper()}, {args.vmx})")
    print(f"  Destination     : {output}\n  Compare disks   : {'yes' if args.verify else 'no'}")
    print(f"  Source MACs     : {'include' if args.keep_mac else 'omit'}")
    print("\n  Disks (system disk first):")
    for i, d in enumerate(disks):
        print(f"    {d.key:<9} {d.fmt:<7} {gib(d.capacity):>13}  {d.volume} {'[BOOT]' if i == 0 else ''}")
    print("\n  Networks:")
    for nic in nics:
        print(f"    {nic.key:<9} {nic.model:<10} -> {args.nic_model:<8} {nic.network}")
    if not nics:
        print("    (none)")
    ancestor = output.parent
    while not ancestor.exists():
        ancestor = ancestor.parent
    free = shutil.disk_usage(ancestor).free
    total = sum(d.capacity for d in disks)
    print(f"\n  Virtual disk capacity : {gib(total)}\n  Available space       : {gib(free)}")
    if free < total * (2 if args.format == "ova" else 1):
        warnings.append("Free space below virtual capacity estimate; compressed size is unknown. Export may fail.")
    if free < 16 * 1024 * 1024:
        raise ExportError("Insufficient available space")
    warnings.extend([
        "Snapshots, guest RAM state, exact CPU/machine type and PVE-specific settings are not migrated.",
        "Controller/NIC models are translated to OVF representations; verify target drivers, boot mode and networks.",
        "Disable HA/automatic starts and prevent concurrent changes until export completes (no PVE lock is taken).",
    ])
    print("\n  Migration notes:")
    for warning in warnings:
        print(f"    ! {warning}")
    if args.dry_run:
        print("\nDry run complete; no files written.")
        return
    if not args.yes and not confirm("Start export"):
        print("Export cancelled; no files written.")
        return
    export(args, cfg, name, disks, nics, output, controller)


if __name__ == "__main__":
    def interrupted(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nExport cancelled.", file=sys.stderr)
        sys.exit(130)
    except (ExportError, OSError, ValueError, KeyError, ET.ParseError, tarfile.TarError) as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        sys.exit(1)
