#!/usr/bin/env python3
"""Proxmox VE VM Exporter - OVF / OVA

Project: RomNero
YouTube: https://www.youtube.com/@RomNero

Export Proxmox VE virtual machines and their attached disks as portable
OVF packages or OVA archives for offline migration to other platforms.
Includes an interactive terminal wizard and a command-line interface.
Uses only the Python standard library and Proxmox/QEMU commands.
Does not start, stop, or change the source VM configuration.
Temporarily activates eligible local LVM/LVM-Thin volumes when needed.

Inspired by the original ovaexport Bash script by FikesMedia.
"""

import argparse
import hashlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

VERSION = "1.0.3"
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
    storage_type: str = ""
    metadata_pending: bool = False


@dataclass
class Nic:
    key: str
    model: str
    network: str
    mac: str
    disconnected: bool


def command_result(*args, live=False):
    command = [str(x) for x in args]
    result = subprocess.run(command, check=False, text=True, errors="replace",
                            stdout=None if live else subprocess.PIPE,
                            stderr=None if live else subprocess.PIPE)
    if result.returncode:
        details = []
        if result.stderr:
            details.append(f"stderr: {result.stderr.strip()}")
        if result.stdout:
            details.append(f"stdout: {result.stdout.strip()}")
        raise ExportError(f"Command failed (exit {result.returncode}): {shlex.join(command)}"
                          + ("\n" + "\n".join(details) if details else ""))
    return result


def run(*args, live=False):
    return (command_result(*args, live=live).stdout or "").strip()


def image_info(source, fmt=None, context="Disk"):
    """Read and validate QEMU metadata; never guess on malformed output."""
    args = ["qemu-img", "info", "--output=json"]
    if fmt:
        args += ["-f", fmt]
    args.append(str(source))
    for attempt in range(2):
        try:
            result = command_result(*args)
        except ExportError as exc:
            raise ExportError(f"{context}: {exc}") from exc
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        try:
            info = json.loads(stdout)
            if not isinstance(info, dict):
                raise ValueError("Expected a JSON object")
            if info.get("format") not in ("raw", "qcow2", "vmdk"):
                raise ValueError(f"Unsupported or missing format: {info.get('format')!r}")
            capacity = info.get("virtual-size")
            if type(capacity) is not int or capacity <= 0:
                raise ValueError(f"Invalid virtual size: {capacity!r}")
        except ValueError as exc:
            if attempt == 0 and not stdout:
                print(f"  WARNING: {context}: qemu-img returned empty stdout; retrying once.",
                      file=sys.stderr, flush=True)
                if stderr:
                    print(f"  stderr: {stderr[:2000]}", file=sys.stderr, flush=True)
                time.sleep(1)
                continue
            raise ExportError(
                f"{context}: invalid qemu-img metadata ({exc})\n"
                f"  Command: {shlex.join(args)}\n"
                f"  Exit code: {result.returncode}\n"
                f"  stdout: {stdout[:2000] or '<empty>'}\n"
                f"  stderr: {stderr[:2000] or '<empty>'}\n"
                "  Export aborted; source disk format/capacity must be verified."
            ) from exc
        if stderr:
            print(f"  WARNING: {context}: {stderr[:2000]}", file=sys.stderr, flush=True)
        if fmt and info["format"] != fmt:
            raise ExportError(f"{context}: expected {fmt}, got {info['format']}")
        return info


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


def json_command(*args):
    try:
        return json.loads(run(*args))
    except ValueError as exc:
        raise ExportError(f"Invalid JSON from {shlex.join([str(a) for a in args])}: {exc}") from exc


@dataclass(frozen=True)
class LogicalVolume:
    name: str
    uuid: str
    attr: str
    size: int
    pool: str

    @property
    def state(self):
        return self.attr[4]

    @property
    def opened(self):
        return self.attr[5] != "-"


def read_lv(name):
    data = json_command("lvs", "--reportformat", "json", "--units", "b", "--nosuffix",
                        "-o", "vg_name,lv_name,lv_uuid,lv_attr,lv_size,pool_lv", "--", name)
    try:
        rows = [row for report in data["report"] for row in report.get("lv", [])]
        if len(rows) != 1:
            raise ValueError("Expected exactly one logical volume")
        row = rows[0]
        actual = f"{row['vg_name'].strip()}/{row['lv_name'].strip()}"
        attr, uuid = row["lv_attr"].strip(), row["lv_uuid"].strip()
        size = Decimal(str(row["lv_size"]).strip())
        if actual != name or len(attr) < 10 or not uuid or size <= 0 or size != int(size):
            raise ValueError("Unexpected LV identity, attributes or size")
        return LogicalVolume(actual, uuid, attr, int(size), row.get("pool_lv", "").strip())
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation) as exc:
        raise ExportError(f"Cannot validate LVM metadata for {name}: {exc}") from exc


def wait_for_block(path, seconds=10):
    deadline = time.monotonic() + seconds
    while not Path(path).is_block_device():
        if time.monotonic() >= deadline:
            raise ExportError(f"Block device did not become available: {path}")
        time.sleep(0.2)


class StorageSession:
    """Track only LVs initially inactive and selected for activation by this run."""

    def __init__(self, vmid, cfg, args):
        self.vmid, self.cfg, self.args = vmid, cfg, args
        self.activated = []
        self.storages = None
        self.lockfile = None

    def __enter__(self):
        # Serialise this exporter per VM. This is NOT a Proxmox VM lock.
        self.lockfile = open(f"/run/lock/romnero-ovf-{self.vmid}.lock", "a")
        try:
            fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lockfile.close()
            raise ExportError(f"Another exporter may be using VM {self.vmid}: {exc}") from exc
        return self

    def storage_config(self, storage_id):
        if self.storages is None:
            data = json_command("pvesh", "get", "/storage", "--output-format", "json")
            if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
                raise ExportError("Unexpected Proxmox storage configuration response")
            self.storages = {x.get("storage"): x for x in data}
        if storage_id not in self.storages:
            raise ExportError(f"Storage configuration not found: {storage_id}")
        return self.storages[storage_id]

    def prepare(self, disk):
        disk.source = run("pvesm", "path", disk.volume)
        if not disk.source or "\n" in disk.source:
            raise ExportError(f"{disk.key}: invalid storage path")
        if disk.source.startswith("rbd:"):
            return
        if not disk.source.startswith("/"):
            raise ExportError(f"{disk.key}: unsupported storage path: {disk.source}")
        if Path(disk.source).exists():
            print(f"  {disk.key}: source already accessible; no activation needed.", flush=True)
            return
        storage_id, volume = disk.volume.split(":", 1)
        storage = self.storage_config(storage_id)
        kind = storage.get("type", "unknown")
        disk.storage_type = kind
        if kind not in ("lvm", "lvmthin"):
            raise ExportError(f"{disk.key}: source path is not accessible: {disk.source}. "
                              f"Automatic activation is not supported for {kind}; check storage availability.")
        if str(storage.get("shared", 0)).lower() not in ("0", "false") or storage.get("base"):
            raise ExportError(f"{disk.key}: automatic activation of shared/base-backed LVM is not supported.")
        if str(storage.get("disable", 0)).lower() not in ("0", "false"):
            raise ExportError(f"{disk.key}: storage {storage_id} is disabled.")
        vg = storage.get("vgname", "")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", vg) or not re.fullmatch(
                rf"vm-{self.vmid}-disk-\d+(?:\.(?:raw|qcow2|vmdk))?", volume):
            raise ExportError(f"{disk.key}: refusing activation of a non-standard or foreign LV.")
        name = f"{vg}/{volume}"
        if disk.source != f"/dev/{name}":
            raise ExportError(f"{disk.key}: resolved path does not match configured LV: {name}")
        ensure_stopped(self.vmid, self.cfg)
        lv = read_lv(name)
        if kind == "lvmthin" and (lv.attr[0] != "V" or lv.pool != storage.get("thinpool")):
            raise ExportError(f"{disk.key}: LV does not belong to the configured thin pool.")
        if kind == "lvm" and (lv.pool or lv.attr[0] not in "-omMrR"):
            raise ExportError(f"{disk.key}: unsupported LVM volume type; activate manually.")
        print(f"  {disk.key}: {disk.volume} [{kind}] -> {disk.source}", flush=True)
        if lv.state == "a":
            # Never deactivate an LV that was already active.
            print("    [INFO] LV already active; waiting for its device node.", flush=True)
            wait_for_block(disk.source)
            return
        if lv.state != "-" or lv.opened:
            raise ExportError(f"{disk.key}: unexpected LV state {lv.attr}; manual review required.")
        if self.args.dry_run and not self.args.activate_dry_run:
            disk.capacity = lv.size
            disk.fmt = "pending"
            disk.metadata_pending = True
            action = "manual activation required (--no-activate)" if self.args.no_activate else "would activate for export"
            print(f"    [PLAN] Inactive LV; {action}. Metadata not inspected.", flush=True)
            return
        if self.args.no_activate:
            raise ExportError(f"{disk.key}: inactive LV; automatic activation disabled (--no-activate).")
        if not shutil.which("lvchange"):
            raise ExportError("Required command missing: lvchange")
        # Record before executing: lvchange may activate the LV and then fail/interruption may occur.
        ensure_stopped(self.vmid, self.cfg)
        latest = read_lv(name)
        if latest.uuid != lv.uuid or latest.state != "-" or latest.opened:
            raise ExportError(f"{disk.key}: LV changed during preparation; refusing activation.")
        self.activated.append(lv)
        print("    [INFO] Temporarily activating inactive LV...", flush=True)
        run("lvchange", "-ay", "-K", "--", name)
        wait_for_block(disk.source)
        current = read_lv(name)
        if current.uuid != lv.uuid or current.state != "a":
            raise ExportError(f"{disk.key}: activation could not be verified.")
        print("    [ OK ] LV activated.", flush=True)

    def __exit__(self, exc_type, exc, tb):
        failures = []
        # Finish cleanup on a normal interrupt/termination; do not allow a second
        # Ctrl+C to interrupt the short recovery steps. SIGKILL cannot be handled.
        handlers = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            if self.activated:
                section("Cleanup", "Restore storage activation state")
            for lv in reversed(self.activated):
                try:
                    ensure_stopped(self.vmid, self.cfg)
                    current = read_lv(lv.name)
                    if current.uuid != lv.uuid:
                        raise ExportError("LV identity changed")
                    if current.state == "-" and not current.opened:
                        print(f"  [ OK ] {lv.name}: already inactive", flush=True)
                        continue
                    if current.state != "a" or current.opened:
                        raise ExportError(f"LV is in use or not safely deactivatable ({current.attr})")
                    run("lvchange", "-an", "--", lv.name)
                    current = read_lv(lv.name)
                    if current.uuid != lv.uuid or current.state != "-" or current.opened:
                        raise ExportError("Original inactive state could not be verified")
                    print(f"  [ OK ] {lv.name}: original inactive state restored", flush=True)
                except (ExportError, OSError, ValueError) as error:
                    failures.append(lv.name)
                    print(f"  WARNING: {lv.name}: cleanup not completed: {error}", file=sys.stderr, flush=True)
        finally:
            self.lockfile.close()
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        if failures:
            message = "Storage cleanup incomplete; check manually: " + ", ".join(failures)
            if exc_type is None:
                raise ExportError(message)
            print("WARNING: " + message, file=sys.stderr)
        return False


def inspect_disk(disk, session):
    session.prepare(disk)
    if disk.metadata_pending:
        return
    # PVE image suffixes identify QCOW2/VMDK even on block devices.
    suffix = Path(disk.source).suffix.lower()
    fmt = None
    if disk.source.startswith("rbd:"):
        fmt = "raw"
    elif suffix in (".raw", ".qcow2", ".vmdk"):
        fmt = suffix[1:]
    elif Path(disk.source).is_block_device():
        fmt = "raw"
    print(f"  Inspecting {disk.key}: {disk.volume} -> {disk.source}", flush=True)
    info = image_info(disk.source, fmt, context=f"{disk.key} ({disk.volume})")
    disk.fmt = info["format"]
    disk.capacity = info["virtual-size"]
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
    # Temporary directory is on the destination filesystem (including /tmp if selected).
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
            info = image_info(target, "vmdk", context=f"Converted disk {d.key}")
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
    section("OK", "Export files created")
    for path in sorted(output.iterdir()):
        print(f"  {path.name:<50} {gib(path.stat().st_size)}")
    print(f"\nLocation: {output}\nDuration: {(time.monotonic() - start) / 60:.1f} minutes")
    print("Source VM configuration was not modified. Keep it stopped until cutover is verified.")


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
    parser.add_argument("--dry-run", action="store_true", help="Plan only; no export files or LV activation by default")
    activation = parser.add_mutually_exclusive_group()
    activation.add_argument("--activate-dry-run", action="store_true",
                            help="With --dry-run, temporarily activate eligible local LVs to inspect actual disk metadata")
    activation.add_argument("--no-activate", action="store_true", help="Never automatically activate inactive LVs")
    parser.add_argument("--yes", action="store_true", help="Skip final confirmation; requires explicit VMID")
    parser.add_argument("--version", action="version", version=f"Proxmox VE VM Exporter {VERSION} | {PROJECT}")
    args = parser.parse_args()
    if not re.fullmatch(r"vmx-\d+", args.vmx):
        parser.error("--vmx must be in vmx-N format")
    if args.vmid is not None and args.vmid <= 0:
        parser.error("VMID must be positive")
    if args.activate_dry_run and not args.dry_run:
        parser.error("--activate-dry-run requires --dry-run")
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
    print("\nChecking source disks...", flush=True)
    print("Keep the VM stopped; disable HA and prevent concurrent storage/VM changes.", flush=True)
    if args.activate_dry_run:
        print("Dry run: temporary LV activation explicitly enabled; original LV state will be restored.", flush=True)
    with StorageSession(args.vmid, cfg, args) as session:
        completed = review_and_export(args, cfg, name, disks, nics, warnings, output, controller, session)
    if completed:
        print("\n[SUCCESS] Export completed; temporary volume cleanup finished.", flush=True)


def review_and_export(args, cfg, name, disks, nics, warnings, output, controller, session):
    for d in disks:
        inspect_disk(d, session)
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
    capacity_label = "Capacity estimate (LV size)" if any(d.metadata_pending for d in disks) else "Virtual disk capacity"
    print(f"\n  {capacity_label}: {gib(total)}\n  Available space       : {gib(free)}")
    if any(d.metadata_pending for d in disks):
        warnings.append("Inactive LV metadata is not inspected; size is provisional. Use --dry-run --activate-dry-run for a full check.")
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
        print("\nDry run complete; no export files written.")
        return
    if not args.yes and not confirm("Start export"):
        print("Export cancelled; no export files written.")
        return
    export(args, cfg, name, disks, nics, output, controller)
    return True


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
