#!/usr/bin/env python3
"""
iiab-deploy - reimage a machine and install Internet-in-a-Box from a PR.

The control host (where this script runs) needs:
  * key-only SSH access to the target (passwordless sudo, or root)
  * Python 3.9+ and PyYAML
  * gh (or GITHUB_TOKEN) for PR metadata
  * git to pre-check that multiple PRs merge cleanly (optional)
  * curl/tar/gzip for staging

The target is expected to be Ubuntu, Raspberry Pi OS, or another
Debian/Ubuntu derivative.  The target's currently-running initramfs is
unpacked with unmkinitramfs, its /init is replaced with a small writer that
streams the new image to the target disk, and the result is kexec'd.  This
works even when the disk being overwritten contains the running root.

After the image is written, the initramfs mounts the new root, injects
cloud-init NoCloud data and a first-boot systemd unit, then kexecs the new
kernel (x86) or reboots (arm64/Raspberry Pi).  The first-boot unit installs
IIAB from the requested PR using vars/local_vars_tiny.yml and then runs the
PR's changed roles.

With --local-device, the script instead behaves like a Raspberry Pi image
writer: it writes a local or downloaded raw image to a USB or microSD device,
mounts the new filesystems, injects the same cloud-init and first-boot payload,
and leaves the device ready to boot.  This mode does not use SSH or kexec.

Examples:
  ./iiab_deploy.py 192.168.1.219 4543
  ./iiab_deploy.py xk@box 4543 --yes --hostname box --disk /dev/nvme0n1
  ./iiab_deploy.py 192.168.1.219 https://github.com/iiab/iiab/pull/4543 \\
      --roles 0-init,7-edu-apps,network,zimantic --netburn
  ./iiab_deploy.py --local-device /dev/disk/by-path/... \\
      --image ~/Downloads/2026-10-06-raspios-trixie-arm64-lite.img.xz 4543
  ./iiab_deploy.py --local-device /dev/disk/by-path/... \\
      --image https://example.com/release/raspios-trixie.img.zst 4543

This tool is intentionally a single file so it can be copied to another
machine.  The remote shell payloads are embedded near the bottom.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, NoReturn

DEFAULT_REPO = "iiab/iiab"
DEFAULT_ADMIN_CONSOLE_REPO = "iiab/iiab-admin-console"
DEFAULT_SSH_PORT = 22
NETBURN_STALL_MINUTES = 15
REMOTE_STAGE = "/var/tmp/iiab-deploy"
STATE_DIR = "/var/lib/iiab-deploy"
LOG_DIR = "/var/log/iiab-deploy"
DEFAULT_CLOUDINIT_USERDATA = os.path.expanduser(
    "~/.local/bin/cloudinit/user-data"
)
DEFAULT_CLOUDINIT_NETWORKCONFIG = os.path.expanduser(
    "~/.local/bin/cloudinit/network-config"
)
LOCAL_PAYLOAD_HELPER = "--_install-local-payload"
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "iiab-deploy",
)
RPI_IMAGE_BASE = "https://downloads.raspberrypi.org/raspios_lite_{arch}_latest"
UBUNTU_IMAGE_BASE = (
    "https://cloud-images.ubuntu.com/releases/26.04/release/"
    "ubuntu-26.04-server-cloudimg-{arch}.img"
)
UBUNTU_SHA256SUMS = (
    "https://cloud-images.ubuntu.com/releases/26.04/release/SHA256SUMS"
)
VIRTUAL_IFACE_PREFIXES = (
    "lo",
    "docker",
    "veth",
    "br",
    "virbr",
    "bond",
    "dummy",
    "ifb",
    "macvlan",
    "vlan",
    "tun",
    "tap",
    "wg",
    "ap",
    "tailscale",
    "zt",
)


class DeployError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(f"[iiab-deploy] {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[iiab-deploy] WARNING: {msg}", file=sys.stderr, flush=True)


def die(msg: str, code: int = 1) -> NoReturn:
    print(f"[iiab-deploy] ERROR: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


@contextlib.contextmanager
def scratch_directory(prefix: str) -> Iterator[str]:
    """Create a temporary directory, tolerating cleanup races."""
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        yield path
    finally:
        # Background processes (notably Git's detached auto-maintenance) can
        # still be writing here when the caller finishes.  Leaving a /tmp
        # directory behind is preferable to failing an otherwise good run.
        shutil.rmtree(path, ignore_errors=True)


def run(
    cmd: list[str],
    *,
    input_text: str | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    die_on_timeout: bool = True,
) -> subprocess.CompletedProcess:
    """Run a local command, dying with a useful message on failure."""
    try:
        p = subprocess.run(
            cmd,
            input=input_bytes if input_bytes is not None else input_text,
            text=input_bytes is None,
            capture_output=capture,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        die(f"command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        if die_on_timeout:
            die(f"command timed out after {timeout}s: {' '.join(cmd)}")
        return subprocess.CompletedProcess(
            cmd, 124, "", f"command timed out after {timeout}s"
        )
    if check and p.returncode != 0:
        stderr = (p.stderr or "").strip() if capture else ""
        die(
            "command failed (exit {})\n  {}\n{}".format(
                p.returncode, " ".join(shlex.quote(c) for c in cmd), stderr
            )
        )
    return p


def sync_filesystem(path: str | Path) -> None:
    """Flush just the filesystem that contains path.

    A bare ``sync`` waits for every dirty filesystem on the host, which can
    stall for minutes behind unrelated writes.  ``sync -f`` (syncfs) flushes
    only the filesystem holding path.  Note that ``fsync`` on the mountpoint
    directory is not a substitute: it does not write back the file data below
    that directory.
    """
    run(["sync", "-f", str(path)])


def _local_privileged_command(cmd: list[str]) -> list[str]:
    if os.geteuid() == 0:
        return cmd
    sudo = shutil.which("sudo")
    if not sudo:
        die("local-device mode requires sudo for device writes and mounts")
    return [sudo, *cmd]


def http_get_text(url: str, timeout: float = 60.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "iiab-deploy/1.0",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        # Fall back to curl, which handles more redirect/proxy setups.
        if shutil.which("curl"):
            p = run(
                ["curl", "-fsSL", "--retry", "3", "--max-time", str(int(timeout)), url],
                check=False,
                die_on_timeout=False,
            )
            if p.returncode == 0:
                return p.stdout
        raise DeployError(f"failed to fetch {url}: {e}") from e


def resolve_url(url: str, timeout: float = 60.0) -> str:
    """Follow redirects without downloading the body, if possible.

    Returns the final URL, or "" when it could not be determined.  Returning
    the original URL here would silently break callers that append a suffix
    (for example a ``.sha256`` checksum URL).
    """
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "iiab-deploy/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl()
    except Exception:
        if shutil.which("curl"):
            p = run(
                [
                    "curl",
                    "-fsSIL",
                    "--max-time",
                    str(int(timeout)),
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{url_effective}",
                    url,
                ],
                check=False,
                die_on_timeout=False,
            )
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.strip()
    return ""


@dataclass
class Remote:
    host: str
    user: str | None = None
    port: int | None = None
    identity: str | None = None
    is_root: bool = False
    can_sudo: bool = False

    @property
    def target(self) -> str:
        if self.user:
            return f"{self.user}@{self.host}"
        return self.host


def parse_address(s: str) -> Remote:
    user: str | None = None
    hostport = s
    if "@" in s:
        user, hostport = s.rsplit("@", 1)
    host = hostport
    port: int | None = None
    if hostport.startswith("["):
        m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", hostport)
        if m:
            host = m.group(1)
            port = int(m.group(2)) if m.group(2) else None
    elif hostport.count(":") == 1:
        h, p = hostport.rsplit(":", 1)
        if p.isdigit():
            host, port = h, int(p)
    return Remote(host=host, user=user, port=port)


def ssh_base(
    remote: Remote,
    *,
    tty: bool = False,
    connect_timeout: int = 15,
    insecure: bool = False,
) -> list[str]:
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
    ]
    if insecure:
        cmd += [
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
        ]
    else:
        cmd += ["-o", "StrictHostKeyChecking=accept-new"]
    if remote.identity:
        cmd += ["-i", remote.identity]
    if remote.port:
        cmd += ["-p", str(remote.port)]
    if tty:
        cmd += ["-tt"]
    cmd.append(remote.target)
    return cmd


def ssh_run(
    remote: Remote,
    script: str,
    *,
    sudo: bool = False,
    check: bool = False,
    timeout: float | None = None,
    insecure: bool = False,
    tty: bool = False,
) -> subprocess.CompletedProcess:
    remote_cmd = "bash -s"
    if sudo and not remote.is_root:
        remote_cmd = "sudo -n bash -s"
    cmd = ssh_base(
        remote, tty=tty, insecure=insecure
    ) + [remote_cmd]
    try:
        p = subprocess.run(
            cmd,
            input=script,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if check:
            die(f"SSH command timed out: {remote.target}")
        return subprocess.CompletedProcess(
            cmd, 124, "", f"SSH command timed out: {remote.target}"
        )
    if check and p.returncode != 0:
        die(
            "SSH command failed on {} (exit {})\n{}\n{}".format(
                remote.target,
                p.returncode,
                (p.stdout or "").strip(),
                (p.stderr or "").strip(),
            )
        )
    return p


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------

PROBE_SH = r'''
set -u
line() { printf '%s=%s\n' "$1" "$2"; }
root_src=$(findmnt -n -o SOURCE / 2>/dev/null || true)
root_disk=""
if [ -n "$root_src" ]; then
    root_disk=$(lsblk -no PKNAME "$root_src" 2>/dev/null | head -1 || true)
fi
line HOSTNAME "$(hostname 2>/dev/null || true)"
line ARCH "$(uname -m 2>/dev/null || true)"
line KERNEL "$(uname -r 2>/dev/null || true)"
line OS_ID "$( . /etc/os-release 2>/dev/null; printf '%s' "${ID:-}" )"
line OS_VERSION "$( . /etc/os-release 2>/dev/null; printf '%s' "${VERSION_ID:-}" )"
line OS_PRETTY "$( . /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-}" )"
line MODEL "$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)"
line RPI_COMPAT "$(tr '\0' ' ' < /proc/device-tree/compatible 2>/dev/null || true)"
line ROOT_SOURCE "$root_src"
line ROOT_DISK "$root_disk"
line ROOT_FSTYPE "$(findmnt -n -o FSTYPE / 2>/dev/null || true)"
line EFI "$([ -d /sys/firmware/efi ] && echo 1 || echo 0)"
secureboot=$(mokutil --sb-state 2>/dev/null | tr '\n' ' ' || true)
if [ -z "$secureboot" ] && [ -d /sys/firmware/efi ]; then
    for v in /sys/firmware/efi/efivars/SecureBoot-*; do
        [ -f "$v" ] || continue
        # efivar data starts after the 4-byte attributes field.
        if [ "$(od -An -t u1 -j 4 -N 1 "$v" 2>/dev/null | tr -d ' ')" = "1" ]; then
            secureboot="SecureBoot enabled"
        else
            secureboot="SecureBoot disabled"
        fi
        break
    done
fi
line SECUREBOOT "$secureboot"
line LOCKDOWN "$(cat /sys/kernel/security/lockdown 2>/dev/null || true)"
line KEXEC "$(command -v kexec 2>/dev/null || true)"
line KEXEC_DISABLED "$(cat /proc/sys/kernel/kexec_load_disabled 2>/dev/null || true)"
line MEM_MB "$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || true)"
line FREE_MB "$(df -Pm /var/tmp 2>/dev/null | awk 'NR==2 {print $4}' || true)"
line IP4 "$(ip -o -4 addr show scope global 2>/dev/null | awk '{print $2" "$4}' | tr '\n' ';' || true)"
line IP6 "$(ip -o -6 addr show scope global 2>/dev/null | awk '{print $2" "$4}' | tr '\n' ';' || true)"
line GATEWAY4 "$(ip -4 route show default 2>/dev/null | awk '/default/ {print $3; exit}' || true)"
line GATEWAY6 "$(ip -6 route show default 2>/dev/null | awk '/default/ {print $3; exit}' || true)"
line DEFAULT_IFACE "$(ip -4 route show default 2>/dev/null | awk '/default/ {print $5; exit}' || true)"
line NICS "$(ls /sys/class/net 2>/dev/null | tr '\n' ' ' || true)"
line WIFI_NICS "$(for n in /sys/class/net/*; do [ -d "$n/wireless" ] && basename "$n"; done 2>/dev/null | tr '\n' ' ' || true)"
line DNS4 "$( (resolvectl dns 2>/dev/null | sed 's/.*: //' | tr ' ' '\n'; awk '/^nameserver/ {print $2}' /etc/resolv.conf 2>/dev/null) | grep -vE '^(127\.|::1$)' | sort -u | tr '\n' ' ' || true)"
line CLOUD_INIT "$(command -v cloud-init 2>/dev/null || true)"
line GIT "$(command -v git 2>/dev/null || true)"
echo DISKS_BEGIN
lsblk -P -b -o NAME,TYPE,SIZE,MODEL,SERIAL,ROTA,TRAN 2>/dev/null \
    || lsblk -P -b -o NAME,TYPE,SIZE,MODEL,SERIAL,ROTA 2>/dev/null \
    || true
echo DISKS_END
'''


def parse_probe(text: str) -> dict[str, Any]:
    data: dict[str, Any] = {"disks": []}
    section = "kv"
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line == "DISKS_BEGIN":
            section = "disks"
            continue
        if line == "DISKS_END":
            section = "kv"
            continue
        if section == "disks":
            fields = dict(re.findall(r'(\w+)="([^"]*)"', line))
            if fields:
                data["disks"].append(fields)
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            data[k] = v
    return data


def probe_remote(remote: Remote) -> dict[str, Any]:
    boot = r'''
set -u
if [ "$(id -u)" -eq 0 ]; then
    echo IS_ROOT=1
    echo CAN_SUDO=1
else
    echo IS_ROOT=0
    if sudo -n true 2>/dev/null; then echo CAN_SUDO=1; else echo CAN_SUDO=0; fi
fi
'''
    p = ssh_run(remote, boot, check=False, timeout=60)
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip()
        die(
            f"cannot SSH to {remote.target}. Check key-only access.\n{msg}"
        )
    info: dict[str, str] = {}
    for line in (p.stdout or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k] = v
    remote.is_root = info.get("IS_ROOT") == "1"
    remote.can_sudo = info.get("CAN_SUDO") == "1"
    if not remote.is_root and not remote.can_sudo:
        die(
            f"{remote.target} needs root or passwordless sudo for this operation."
        )
    p = ssh_run(
        remote,
        PROBE_SH,
        sudo=not remote.is_root,
        check=False,
        timeout=120,
    )
    if p.returncode != 0:
        die(
            "failed to probe {} (exit {})\n{}".format(
                remote.target, p.returncode, (p.stderr or "").strip()
            )
        )
    data = parse_probe(p.stdout or "")
    data["_remote_is_root"] = remote.is_root
    data["_remote_can_sudo"] = remote.can_sudo
    return data


def parse_ip_map(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in value.split(";"):
        item = item.strip()
        if not item:
            continue
        parts = item.split(None, 1)
        if len(parts) == 2:
            out.setdefault(parts[0], parts[1])
    return out


def prefix_to_netmask(cidr: str) -> str:
    if "/" not in cidr:
        return ""
    prefix = cidr.rsplit("/", 1)[1]
    if not prefix.isdigit():
        return ""
    n = int(prefix)
    if not 0 <= n <= 32:
        return ""
    mask = (0xFFFFFFFF << (32 - n)) & 0xFFFFFFFF if n else 0
    return ".".join(str((mask >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def is_raspberry_pi(probe: dict[str, Any]) -> bool:
    model = str(probe.get("MODEL", "")).lower()
    return "raspberry pi" in model or "bcm2" in model


def rpi_arm64_capability(probe: dict[str, Any]) -> bool | None:
    """Return whether the Raspberry Pi hardware can boot arm64, if known."""
    compat = str(probe.get("RPI_COMPAT", "")).lower()
    if any(
        soc in compat
        for soc in ("bcm2837", "bcm2710", "bcm2711", "bcm2712")
    ):
        return True
    if any(soc in compat for soc in ("bcm2835", "bcm2836")):
        return False

    model = str(probe.get("MODEL", "")).lower()
    if re.search(r"raspberry pi (3|4|5|zero 2|400|cm4|cm5)\b", model):
        return True
    if re.search(r"raspberry pi 2 model b rev 1\.2\b", model):
        return True
    return None


# ---------------------------------------------------------------------------
# PR resolution
# ---------------------------------------------------------------------------


@dataclass
class PRInfo:
    repo: str
    number: int
    title: str
    url: str
    state: str
    draft: bool
    head_ref: str
    head_sha: str
    merge_ref: str
    changed_files: list[str] = field(default_factory=list)
    auto_roles: list[str] = field(default_factory=list)
    modules_changed: bool = False
    cross_repo: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "state": self.state,
            "draft": self.draft,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "merge_ref": self.merge_ref,
            "changed_files": self.changed_files,
            "auto_roles": self.auto_roles,
            "modules_changed": self.modules_changed,
            "cross_repo": self.cross_repo,
        }


@dataclass
class PRSet:
    items: list[PRInfo]

    @property
    def repo(self) -> str:
        return self.items[0].repo

    @property
    def number(self) -> int:
        return self.items[0].number

    @property
    def numbers(self) -> list[int]:
        return [pr.number for pr in self.items]

    @property
    def title(self) -> str:
        return self.items[0].title

    @property
    def url(self) -> str:
        return self.items[0].url

    @property
    def urls(self) -> list[str]:
        return [pr.url for pr in self.items]

    @property
    def state(self) -> str:
        return self.items[0].state if len(self.items) == 1 else "MULTIPLE"

    @property
    def draft(self) -> bool:
        return any(pr.draft for pr in self.items)

    @property
    def refs(self) -> list[str]:
        return [pr.merge_ref or pr.head_ref for pr in self.items]

    @property
    def merge_ref(self) -> str:
        return self.items[0].merge_ref

    @property
    def head_ref(self) -> str:
        return self.items[0].head_ref

    @property
    def head_sha(self) -> str:
        return self.items[0].head_sha

    @property
    def ref_heads(self) -> list[str]:
        return [pr.head_ref for pr in self.items]

    @property
    def head_shas(self) -> list[str]:
        return [pr.head_sha for pr in self.items]

    @property
    def merge_refs(self) -> list[str]:
        return [pr.merge_ref for pr in self.items]

    @property
    def changed_files(self) -> list[str]:
        return sorted({path for pr in self.items for path in pr.changed_files})

    @property
    def auto_roles(self) -> list[str]:
        return sorted({role for pr in self.items for role in pr.auto_roles})

    @property
    def modules_changed(self) -> bool:
        return any(pr.modules_changed for pr in self.items)

    def as_dict(self) -> dict[str, Any]:
        data = self.items[0].as_dict()
        data.update(
            {
                "numbers": self.numbers,
                "urls": self.urls,
                "prs": [pr.as_dict() for pr in self.items],
                "changed_files": self.changed_files,
                "auto_roles": self.auto_roles,
                "modules_changed": self.modules_changed,
            }
        )
        return data


def parse_pr_arg(
    arg: str, default_repo: str = DEFAULT_REPO
) -> tuple[str, int]:
    """Accept a number, owner/repo#number, or a full GitHub pull URL."""
    m = re.match(
        r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:/.*)?$",
        arg.strip(),
    )
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    m = re.match(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)$", arg.strip())
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    if arg.strip().isdigit():
        return default_repo, int(arg.strip())
    die(f"could not parse PR {arg!r} (use 4543 or a github.com/.../pull/4543 URL)")


def parse_pr_args(
    arg: str, default_repo: str = DEFAULT_REPO
) -> list[tuple[str, int]]:
    """Accept comma-separated numbers, PR references, or full GitHub URLs."""
    values = [value.strip() for value in arg.split(",")]
    if not values or any(not value for value in values):
        die(f"could not parse PR {arg!r} (PRs must be comma-separated)")
    return [parse_pr_arg(value, default_repo) for value in values]


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def _github_api_json(url: str) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "iiab-deploy/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise DeployError(f"GitHub API request failed: {url}: {e}") from e


def _gh_pr_files(repo: str, number: int) -> list[str] | None:
    """List every changed path, past gh's 100-file limit for ``pr view``."""
    if not _gh_available():
        return None
    p = run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/pulls/{number}/files?per_page=100",
            "--jq",
            ".[].filename",
        ],
        check=False,
        timeout=120,
        die_on_timeout=False,
    )
    if p.returncode != 0:
        return None
    return [line.strip() for line in (p.stdout or "").splitlines() if line.strip()]


def resolve_pr(repo: str, number: int) -> PRInfo:
    fields: dict[str, Any] = {
        "number": number,
        "title": "",
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": "UNKNOWN",
        "isDraft": False,
        "headRefName": "",
        "headRefOid": "",
        "isCrossRepository": False,
        "files": [],
    }
    if _gh_available():
        p = run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,title,url,state,isDraft,headRefName,headRefOid,"
                "isCrossRepository,files",
            ],
            check=False,
            timeout=120,
            die_on_timeout=False,
        )
        if p.returncode == 0:
            try:
                parsed = json.loads(p.stdout)
            except json.JSONDecodeError:
                warn("gh returned non-JSON PR metadata; falling back to the API")
            else:
                fields.update(parsed)
                # gh pr view caps its file list; fetch every page instead.
                all_files = _gh_pr_files(repo, number)
                if all_files is None:
                    warn(
                        "could not list every changed file with gh; "
                        "changed-role detection may be incomplete"
                    )
                else:
                    fields["files"] = [{"path": path} for path in all_files]
        else:
            warn("gh pr view failed; falling back to the GitHub API")
    if not fields.get("title") and fields.get("state") == "UNKNOWN":
        meta = _github_api_json(f"https://api.github.com/repos/{repo}/pulls/{number}")
        fields.update(
            {
                "number": meta.get("number", number),
                "title": meta.get("title", ""),
                "url": meta.get("html_url", fields["url"]),
                "state": meta.get("state", "UNKNOWN").upper(),
                "isDraft": meta.get("draft", False),
                "headRefName": (meta.get("head") or {}).get("ref", ""),
                "headRefOid": (meta.get("head") or {}).get("sha", ""),
                "isCrossRepository": meta.get("head", {}).get("repo", {}).get(
                    "full_name", repo
                )
                != repo,
            }
        )
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            chunk = _github_api_json(
                f"https://api.github.com/repos/{repo}/pulls/{number}/files"
                f"?per_page=100&page={page}"
            )
            if not chunk:
                break
            files.extend(chunk)
            if len(chunk) < 100:
                break
            page += 1
        fields["files"] = files

    changed = [
        str(f.get("path", ""))
        for f in (fields.get("files") or [])
        if f.get("path")
    ]
    auto_roles = sorted(
        {
            m.group(1)
            for path in changed
            if (m := re.match(r"^roles/([^/]+)/", path))
        }
    )
    modules_changed = any(p.startswith("modules/") for p in changed)

    # Prefer the merge ref (what GitHub would test), then the PR head.
    merge_ref = ""
    head_ref = f"refs/pull/{number}/head"
    if shutil.which("git"):
        p = run(
            [
                "git",
                "ls-remote",
                f"https://github.com/{repo}.git",
                f"refs/pull/{number}/merge",
                f"refs/pull/{number}/head",
            ],
            check=False,
            timeout=120,
            die_on_timeout=False,
        )
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == f"refs/pull/{number}/merge":
                    merge_ref = parts[1]
    if not merge_ref:
        warn(
            f"no merge ref for {repo}#{number}; the first boot will fetch "
            f"{head_ref} instead"
        )

    return PRInfo(
        repo=repo,
        number=number,
        title=str(fields.get("title", "")),
        url=str(fields.get("url", "")),
        state=str(fields.get("state", "UNKNOWN")),
        draft=bool(fields.get("isDraft", False)),
        head_ref=head_ref,
        head_sha=str(fields.get("headRefOid", "")),
        merge_ref=merge_ref,
        changed_files=changed,
        auto_roles=auto_roles,
        modules_changed=modules_changed,
        cross_repo=bool(fields.get("isCrossRepository", False)),
    )


def resolve_admin_console_pr_set(arg: str | None) -> PRSet:
    if not arg:
        return PRSet([])
    prs: list[PRInfo] = []
    for repo, number in parse_pr_args(arg, DEFAULT_ADMIN_CONSOLE_REPO):
        if repo != DEFAULT_ADMIN_CONSOLE_REPO:
            die(
                f"Admin Console PR must be from {DEFAULT_ADMIN_CONSOLE_REPO}, "
                f"not {repo}"
            )
        log(f"resolving Admin Console {repo}#{number}")
        pr = resolve_pr(repo, number)
        if not (pr.merge_ref or pr.head_ref):
            die("could not determine a ref to fetch for the Admin Console PR")
        prs.append(pr)
    return PRSet(prs)


def resolve_admin_console_refs(arg: str | None) -> list[str]:
    return resolve_admin_console_pr_set(arg).refs


def resolve_pr_set(arg: str) -> PRSet:
    prs: list[PRInfo] = []
    for repo, number in parse_pr_args(arg):
        log(f"resolving {repo}#{number}")
        pr = resolve_pr(repo, number)
        if not (pr.merge_ref or pr.head_ref):
            die("could not determine a ref to fetch for the PR")
        prs.append(pr)
    repos = {pr.repo for pr in prs}
    if len(repos) != 1:
        die("all IIAB PRs must be from the same repository")
    return PRSet(prs)


def check_pr_merges(pr: PRSet, *, enabled: bool = True) -> None:
    """Replay first boot's PR merges in a temporary repository.

    First boot checks out the first PR (preferring GitHub's merge ref) and
    merges every later PR on top with ``git merge --no-ff``.  Doing the same
    here, in the order provided, reports conflicts before the target is
    touched.  Single-PR sets are trivially clean.
    """
    if len(pr.items) < 2:
        return
    if not enabled:
        log("PR merge check: skipped (--skip-merge-check)")
        return
    if not shutil.which("git"):
        warn("PR merge check: git is not installed; skipping")
        return

    log(f"PR merge check: replaying {len(pr.items)} PRs in order")
    env = dict(os.environ)
    # A credential prompt would hang a non-interactive deploy.
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "true")

    with scratch_directory("iiab-deploy-merge-") as tmp:

        def git(*args: str, timeout: float = 300) -> subprocess.CompletedProcess:
            return run(
                [
                    "git",
                    "-C", tmp,
                    # Fetch can detach auto-maintenance, which then keeps
                    # writing into .git/objects/pack after fetch returns.
                    "-c", "gc.auto=0",
                    "-c", "maintenance.auto=false",
                    *args,
                ],
                check=False,
                timeout=timeout,
                die_on_timeout=False,
                env=env,
            )

        init = run(["git", "init", "--quiet", tmp], check=False, env=env)
        if init.returncode != 0:
            warn("PR merge check: could not create a scratch repository; skipping")
            return
        git("remote", "add", "origin", f"https://github.com/{pr.repo}.git")

        def fetch_pr(item: PRInfo) -> str:
            sha = ""
            # Same fallback order as first boot: merge ref, head ref, head SHA.
            for ref in (item.merge_ref, item.head_ref, item.head_sha):
                if not ref:
                    continue
                if git("fetch", "--quiet", "--no-tags", "origin", ref).returncode:
                    continue
                resolved = git("rev-parse", "--verify", "FETCH_HEAD^{commit}")
                sha = resolved.stdout.strip()
                if resolved.returncode == 0 and sha:
                    break
            if not sha:
                die(
                    f"PR merge check: could not fetch any ref for "
                    f"{item.repo}#{item.number}; first boot would fail too"
                )
            log(f"  fetched {item.repo}#{item.number} ({sha[:12]})")
            return sha

        first_sha = fetch_pr(pr.items[0])
        if git("checkout", "--quiet", "--detach", first_sha).returncode != 0:
            die("PR merge check: could not check out the first PR")

        for index in range(1, len(pr.items)):
            earlier = pr.items[index - 1]
            item = pr.items[index]
            # Fetch lazily so a conflict fails the check before the remaining
            # PRs cost a network round trip each.
            sha = fetch_pr(item)
            merged = git(
                "-c",
                "user.name=iiab-deploy",
                "-c",
                "user.email=iiab-deploy@localhost",
                "-c",
                "commit.gpgsign=false",
                "merge",
                "--no-edit",
                "--no-ff",
                sha,
            )
            if merged.returncode == 0:
                log(
                    f"  {earlier.repo}#{earlier.number} + "
                    f"{item.repo}#{item.number}: clean"
                )
                continue
            conflicts = git("diff", "--name-only", "--diff-filter=U")
            paths = [
                line.strip()
                for line in (conflicts.stdout or "").splitlines()
                if line.strip()
            ]
            git("merge", "--abort")
            detail = ", ".join(paths)
            if not detail:
                detail = (merged.stderr or merged.stdout or "").strip()
            die(
                f"PR merge check: {item.repo}#{item.number} does not merge "
                f"cleanly after {', '.join(f'#{p.number}' for p in pr.items[:index])}"
                + (f"; conflicts: {detail}" if detail else "")
            )
    log("PR merge check: all PRs merge cleanly")


# ---------------------------------------------------------------------------
# Image selection
# ---------------------------------------------------------------------------


@dataclass
class ImageInfo:
    label: str
    url: str
    sha256: str
    compression: str  # xz | gzip | zstd | qcow2 | none


def is_remote_image(source: str) -> bool:
    return bool(re.match(r"https?://", source, re.IGNORECASE))


def _compression_from_name(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".xz"):
        return "xz"
    if lower.endswith((".gz", ".gzip")):
        return "gzip"
    if lower.endswith((".zst", ".zstd")):
        return "zstd"
    return "none"


def _url_image_label(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    label = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    if not label:
        die(f"could not determine an image file name from {url}")
    # Keep cached downloads from escaping the cache directory or acquiring
    # shell-hostile characters from an unusual URL.
    return re.sub(r"[^A-Za-z0-9._+-]", "_", label)


def remote_image_info(url: str, disable_verify: bool = False) -> ImageInfo:
    label = _url_image_label(url)
    if label.lower().endswith((".qcow2", ".qcow")):
        die("local-device mode accepts raw images, not qcow2; convert it first")
    sha256 = ""
    if not disable_verify:
        parts = urllib.parse.urlsplit(url)
        checksum_url = urllib.parse.urlunsplit(
            parts._replace(path=parts.path + ".sha256", query="", fragment="")
        )
        try:
            text = http_get_text(checksum_url, timeout=20)
        except DeployError:
            log(f"no checksum available at {checksum_url}")
        else:
            fields = text.split()
            if fields and re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
                sha256 = fields[0]
            else:
                warn(f"invalid SHA-256 checksum at {checksum_url}")
    return ImageInfo(
        label=label,
        url=url,
        sha256=sha256,
        compression=_compression_from_name(label),
    )


def local_image_info(path_text: str) -> tuple[Path, ImageInfo]:
    path = Path(path_text).expanduser()
    if not path.is_file():
        die(f"local image not found: {path}")
    if path.name.lower().endswith((".qcow2", ".qcow")):
        die("local-device mode accepts raw images, not qcow2; convert it first")
    compression = _compression_from_name(path.name)
    sha256 = ""
    for checksum_path in (
        Path(str(path) + ".sha256"),
        path.with_suffix(".sha256"),
    ):
        if not checksum_path.is_file():
            continue
        fields = checksum_path.read_text(encoding="utf-8").split()
        if not fields or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
            die(f"invalid SHA-256 checksum file: {checksum_path}")
        sha256 = fields[0]
        break
    return path.resolve(), ImageInfo(
        label=path.name,
        url=str(path.resolve()),
        sha256=sha256,
        compression=compression,
    )


def choose_image(profile: str, arch: str) -> ImageInfo:
    if profile == "rpi":
        if arch in ("aarch64", "arm64", "armv7l"):
            rpi_arch = "arm64"
        elif arch == "armv6l":
            die(
                "the Raspberry Pi reports armv6l (Pi 1/Zero); the required "
                "Raspberry Pi OS Lite arm64 image cannot boot on it"
            )
        else:
            die(f"cannot pick a Raspberry Pi image for architecture {arch}")
        final = resolve_url(RPI_IMAGE_BASE.format(arch=rpi_arch))
        if not final or final.rstrip("/").endswith("_latest"):
            die(
                "could not resolve "
                + RPI_IMAGE_BASE.format(arch=rpi_arch)
                + " to a dated image URL; check network access to "
                "downloads.raspberrypi.org"
            )
        sha_text = http_get_text(final + ".sha256")
        first = sha_text.split()
        if not first:
            die(f"could not parse checksum from {final}.sha256")
        label = final.rsplit("/", 1)[-1]
        return ImageInfo(label=label, url=final, sha256=first[0], compression="xz")

    if arch in ("x86_64", "amd64"):
        u_arch = "amd64"
    elif arch in ("aarch64", "arm64"):
        u_arch = "arm64"
    else:
        die(f"Ubuntu 26.04 cloud images are not available for {arch}")
    url = UBUNTU_IMAGE_BASE.format(arch=u_arch)
    filename = url.rsplit("/", 1)[-1]
    sums = http_get_text(UBUNTU_SHA256SUMS)
    sha = ""
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            sha = parts[0]
            break
    if not sha:
        die(f"could not find {filename} in {UBUNTU_SHA256SUMS}")
    return ImageInfo(
        label=filename, url=url, sha256=sha, compression="qcow2"
    )


# ---------------------------------------------------------------------------
# cloud-init / network rewriting
# ---------------------------------------------------------------------------


def _load_yaml():
    try:
        import yaml  # type: ignore
    except ImportError:
        return None
    return yaml


def parse_post_user(user_data: str, profile: str) -> str:
    yaml = _load_yaml()
    if yaml:
        try:
            data = yaml.safe_load(user_data) or {}
            users = data.get("users") or []
            for user in users:
                if isinstance(user, dict) and user.get("name"):
                    # "default" is cloud-init's reserved placeholder, not a
                    # real login name.
                    if str(user["name"]) != "default":
                        return str(user["name"])
        except Exception:
            pass
    m = re.search(
        r"^\s*-\s*name:\s*['\"]?([A-Za-z0-9_.-]+)", user_data, re.MULTILINE
    )
    if m and m.group(1) != "default":
        return m.group(1)
    return "pi" if profile == "rpi" else "ubuntu"


def rewrite_user_data(text: str, hostname: str) -> str:
    lines = text.splitlines()
    found = False
    for i, line in enumerate(lines):
        if re.match(r"^\s*hostname\s*:", line):
            lines[i] = f"hostname: {hostname}"
            found = True
            break
    if not found:
        lines.insert(0, f"hostname: {hostname}")
    return "\n".join(lines) + "\n"


def _remap_section(
    section: Any, candidates: list[str]
) -> dict[str, Any]:
    if not isinstance(section, dict):
        return {}
    out: dict[str, Any] = {}
    used: set[str] = set()
    # Pass 1: keys that already name a real candidate keep their name, so
    # placeholders in pass 2 cannot claim their slot.
    for key, cfg in section.items():
        if key in candidates:
            used.add(key)
            out[key] = dict(cfg) if isinstance(cfg, dict) else {}
    # Pass 2: remaining keys (placeholders) take the next unused candidate.
    for key, cfg in section.items():
        if key in candidates:
            continue
        new_key = next((c for c in candidates if c not in used), "")
        if not new_key:
            continue
        used.add(new_key)
        config = dict(cfg) if isinstance(cfg, dict) else {}
        # The template selected the device by a placeholder name (or by
        # match rules for the old hardware).  The ID now names the real
        # interface, so stale selectors would stop this config from
        # applying at all.
        config.pop("match", None)
        config.pop("set-name", None)
        out[new_key] = config
    return out


def physical_nics(probe: dict[str, Any]) -> list[str]:
    """Return the NICs that should exist on a freshly imaged system.

    IIAB (and container/VPN tooling) adds virtual interfaces such as ``br0``,
    ``ap0`` and ``tailscale0`` to the running system.  They must not be used as
    pin targets or as stand-ins for the new system's physical NICs.
    """
    all_nics = str(probe.get("NICS", "")).split()
    physical = [
        n for n in all_nics if not n.startswith(VIRTUAL_IFACE_PREFIXES)
    ]
    return physical or all_nics


def primary_interface(probe: dict[str, Any]) -> str:
    nics = physical_nics(probe)
    wifi = set(str(probe.get("WIFI_NICS", "")).split()) & set(nics)
    eth = [n for n in nics if n not in wifi]
    default_iface = str(probe.get("DEFAULT_IFACE", ""))
    if default_iface in nics:
        return default_iface
    if eth:
        return eth[0]
    if wifi:
        return sorted(wifi)[0]
    return ""


def apply_network_overrides(
    probe: dict[str, Any],
    *,
    ip: str | None = None,
    gateway: str | None = None,
    dns: str | None = None,
) -> dict[str, Any]:
    """Return a probe copy with user-supplied network values.

    The IPv4 override must include a prefix, e.g. 192.168.1.50/24, because the
    netplan address and IIAB's netmask are both derived from it.
    """
    if not ip and not gateway and not dns:
        return probe
    out = dict(probe)
    if ip:
        if "/" not in ip:
            die("--ip must include a prefix, for example --ip 192.168.1.50/24")
        try:
            iface = ipaddress.ip_interface(ip)
        except ValueError as e:
            die(f"invalid --ip {ip!r}: {e}")
        if iface.version != 4:
            die("--ip must be an IPv4 address")
        primary = primary_interface(out)
        if not primary:
            die("could not determine the primary interface for --ip")
        out["DEFAULT_IFACE"] = primary
        out["IP4"] = f"{primary} {iface};"
    if gateway:
        try:
            gw = ipaddress.ip_address(gateway)
        except ValueError as e:
            die(f"invalid --gateway {gateway!r}: {e}")
        if gw.version != 4:
            die("--gateway must be an IPv4 address")
        out["GATEWAY4"] = str(gw)
    if dns:
        servers = [s for s in re.split(r"[\s,]+", dns) if s]
        for server in servers:
            try:
                ipaddress.ip_address(server)
            except ValueError as e:
                die(f"invalid --dns address {server!r}: {e}")
        out["DNS4"] = " ".join(servers)
    return out


def _ip_family(value: Any) -> int:
    """Return 4 or 6 for an address/CIDR/route string, 0 when unknown."""
    if not isinstance(value, str):
        return 0
    try:
        return ipaddress.ip_network(value, strict=False).version
    except ValueError:
        return 0


def _strip_ipv4_static(cfg: dict[str, Any]) -> bool:
    """Remove static IPv4 addressing so DHCPv4 can take over."""
    changed = False
    addresses = cfg.get("addresses")
    if isinstance(addresses, list):
        kept = [a for a in addresses if _ip_family(a) != 4]
        changed = changed or kept != addresses
        if kept:
            cfg["addresses"] = kept
        else:
            cfg.pop("addresses", None)
    routes = cfg.get("routes")
    if isinstance(routes, list):
        kept = [
            r
            for r in routes
            if not (
                isinstance(r, dict)
                and (
                    _ip_family(str(r.get("to", ""))) == 4
                    or _ip_family(str(r.get("via", ""))) == 4
                )
            )
        ]
        changed = changed or kept != routes
        if kept:
            cfg["routes"] = kept
        else:
            cfg.pop("routes", None)
    if "gateway4" in cfg:
        cfg.pop("gateway4", None)
        changed = True
    return changed


def rewrite_network_config(
    text: str,
    probe: dict[str, Any],
    *,
    pin_ip: bool = True,
    pin_ipv6: bool = True,
) -> tuple[str, list[str]]:
    """Rename placeholder interfaces and pin the current addresses.

    Both the plain network-config v2 form (``version: 2`` at the top level, as
    NoCloud documents) and the netplan-style ``network:`` wrapper are accepted.
    The output is always the plain form: cloud-init's NoCloud datasource reads
    ``version`` from the top level and only then hands the config to netplan.
    Stale ``match:``/``set-name:`` selectors are dropped when a placeholder ID
    is renamed, so the config applies to the probed NICs.

    Returns (yaml_text, notes).  Unknown/unmanaged interface names are dropped,
    because netplan refuses to apply a config that references a missing NIC.
    """
    notes: list[str] = []
    nics = physical_nics(probe)
    wifi = set(str(probe.get("WIFI_NICS", "")).split()) & set(nics)
    eth = [n for n in nics if n not in wifi]
    primary = primary_interface(probe)

    yaml = _load_yaml()
    if yaml is None:
        warn("PyYAML is not installed; only placeholder interface names are rewritten")
        out = text
        if eth:
            out = re.sub(r"(?m)^(\s*)eth0:", rf"\1{eth[0]}:", out)
        if wifi:
            out = re.sub(
                r"(?m)^(\s*)wlan0:", rf"\1{sorted(wifi)[0]}:", out
            )
        elif "wifis:" in out:
            notes.append("target has no WiFi NIC; review/remove the wifis section")
        return out, notes

    try:
        data = yaml.safe_load(text) or {}
    except Exception as e:
        die(f"failed to parse network-config as YAML: {e}")
    if not isinstance(data, dict):
        die("network-config must be a YAML mapping")

    wrapped = isinstance(data.get("network"), dict)
    if wrapped:
        outer = data
        data = dict(outer["network"])
        extra = sorted(set(outer) - {"network"})
        if extra:
            warn(
                "network-config: ignoring top-level keys outside network: "
                + ", ".join(extra)
            )
        if "version" not in data:
            die("network-config: the network: mapping has no version")

    version = data.get("version")
    if version is not None and version != 2:
        die(
            "network-config must be version 2 "
            f"(found version {version!r}); convert it before deploying"
        )

    ethernets = _remap_section(data.get("ethernets"), eth)
    wifis = _remap_section(data.get("wifis"), sorted(wifi))
    if not wifis and "wifis" in data:
        notes.append("target has no WiFi NIC; dropped the wifis section")
    if not ethernets and "ethernets" in data:
        notes.append("target has no matching Ethernet NIC; dropped ethernets")

    target_cfg: dict[str, Any] = {}
    section_name = ""
    if primary in eth:
        section_name = "ethernets"
        target_cfg = ethernets.setdefault(primary, {})
        if not target_cfg:
            target_cfg["dhcp4"] = True
    elif primary in wifi:
        section_name = "wifis"
        target_cfg = wifis.setdefault(primary, {})
        if not target_cfg:
            target_cfg["dhcp4"] = True
        if "access-points" not in target_cfg:
            notes.append(
                f"target uses WiFi ({primary}) but the network-config has no "
                "access-points for it; WiFi may not associate"
            )
    elif eth or wifi:
        notes.append(
            "could not determine the primary interface; leaving DHCP as-is"
        )

    ip4 = parse_ip_map(str(probe.get("IP4", "")))
    ip6 = parse_ip_map(str(probe.get("IP6", "")))
    gw4 = str(probe.get("GATEWAY4", "")).strip()
    gw6 = str(probe.get("GATEWAY6", "")).strip()
    dns = str(probe.get("DNS4", "")).split() or ["1.1.1.1", "8.8.8.8"]

    if section_name:
        pin4 = (
            pin_ip
            and primary in ip4
            and not ip4[primary].startswith("169.254.")
        )
        pin6 = (
            pin_ipv6
            and primary in ip6
            and bool(gw6)
            and not gw6.startswith("fe80:")
        )

        # Keep static addressing for families we are not pinning.  IPv4 is
        # special: it falls back to DHCP below, so stale IPv4 config is
        # dropped rather than preserved.
        addresses: list[str] = []
        template_addresses = target_cfg.get("addresses")
        if isinstance(template_addresses, list):
            addresses.extend(
                str(a)
                for a in template_addresses
                if _ip_family(a) != 4 and not (pin6 and _ip_family(a) == 6)
            )
        routes: list[dict[str, Any]] = []
        template_routes = target_cfg.get("routes")
        if isinstance(template_routes, list):
            for route in template_routes:
                if not isinstance(route, dict):
                    continue
                family = _ip_family(str(route.get("to", ""))) or _ip_family(
                    str(route.get("via", ""))
                )
                if family == 4:
                    continue  # rebuilt from the pinned gateway, or DHCPv4
                if family == 6 and pin6:
                    continue  # rebuilt from the pinned gateway
                routes.append(route)

        pinned: list[str] = []
        if pin4:
            addresses.insert(0, ip4[primary])
            target_cfg["dhcp4"] = False
            target_cfg.pop("dhcp4-overrides", None)
            target_cfg.pop("gateway4", None)
            pinned.append(f"IPv4 {ip4[primary]}")
            if gw4:
                routes.insert(0, {"to": "default", "via": gw4})
                pinned.append(f"gateway {gw4}")
            else:
                notes.append(
                    f"no default IPv4 gateway was found; {primary} will have "
                    "a static address but no route"
                )
        else:
            cleared = _strip_ipv4_static(target_cfg)
            target_cfg["dhcp4"] = True
            if pin_ip:
                notes.append(f"no usable IPv4 on {primary}; using DHCP")
            elif cleared:
                notes.append(
                    f"cleared static IPv4 config on {primary}; using DHCP"
                )
        if pin6:
            addresses.append(ip6[primary])
            target_cfg["dhcp6"] = False
            target_cfg["accept-ra"] = False
            target_cfg.pop("dhcp6-overrides", None)
            target_cfg.pop("gateway6", None)
            if gw6:
                routes.append({"to": "::/0", "via": gw6})
                pinned.append(f"gateway {gw6}")
            pinned.append(f"IPv6 {ip6[primary]}")
        if addresses:
            target_cfg["addresses"] = addresses
        else:
            target_cfg.pop("addresses", None)
        if routes:
            target_cfg["routes"] = routes
        else:
            target_cfg.pop("routes", None)
        if pin4 or pin6:
            target_cfg["nameservers"] = {"addresses": dns}
        if pinned:
            notes.append(f"pinned {'; '.join(pinned)} on {primary}")

    if ethernets:
        data["ethernets"] = ethernets
    else:
        data.pop("ethernets", None)
    if wifis:
        data["wifis"] = wifis
    else:
        data.pop("wifis", None)
    data["version"] = 2

    out = yaml.safe_dump(
        data,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    )
    return out, notes


def normalize_local_network_config(text: str) -> str:
    """Normalize a local NoCloud config without renaming its interfaces."""
    yaml = _load_yaml()
    if yaml is None:
        return text
    try:
        data = yaml.safe_load(text) or {}
    except Exception as e:
        die(f"failed to parse network-config as YAML: {e}")
    if not isinstance(data, dict):
        die("network-config must be a YAML mapping")
    if isinstance(data.get("network"), dict):
        outer = data
        data = dict(outer["network"])
        extra = sorted(set(outer) - {"network"})
        if extra:
            warn(
                "network-config: ignoring top-level keys outside network: "
                + ", ".join(extra)
            )
    version = data.get("version")
    if version is not None and version != 2:
        die(
            "network-config must be version 2 "
            f"(found version {version!r}); convert it before deploying"
        )
    data["version"] = 2
    return yaml.safe_dump(
        data,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    )


def choose_disk(
    probe: dict[str, Any], requested: str | None
) -> tuple[str, dict[str, Any], bool]:
    """Return (device, lsblk fields, is_root_disk)."""
    disks = [
        d
        for d in probe.get("disks", [])
        if d.get("TYPE") == "disk"
        and not d.get("NAME", "").startswith(
            ("loop", "zram", "ram", "sr", "fd", "dm-")
        )
    ]
    if not disks:
        die("no block devices found on the target")
    root_disk = str(probe.get("ROOT_DISK", ""))
    by_name = {d["NAME"]: d for d in disks}

    if requested:
        name = requested
        name = name.removeprefix("/dev/")
        name = name.split("/")[-1]
        if name not in by_name:
            die(
                f"{requested} is not a whole disk on the target. Candidates: "
                + ", ".join(f"/dev/{n}" for n in sorted(by_name))
            )
        return f"/dev/{name}", by_name[name], name == root_disk

    if len(disks) == 1:
        name = disks[0]["NAME"]
        return f"/dev/{name}", disks[0], name == root_disk

    die(
        "multiple disks found; pass --disk with one of:\n"
        + "\n".join(
            "  /dev/{:<12} {:>10}  {}  {}".format(
                d["NAME"],
                d.get("SIZE", "?"),
                "ROOT" if d["NAME"] == root_disk else "    ",
                d.get("MODEL", ""),
            )
            for d in sorted(disks, key=lambda x: x["NAME"])
        )
    )


def _device_mounts(device: str) -> list[tuple[str, str]]:
    p = run(
        ["lsblk", "-nrpo", "NAME,MOUNTPOINT", device],
        check=False,
        timeout=30,
        die_on_timeout=False,
    )
    mounts: list[tuple[str, str]] = []
    for line in (p.stdout or "").splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2 and fields[1].strip() not in ("", "-"):
            mounts.append((fields[0], fields[1].strip()))
    return mounts


def _root_disk_paths() -> set[str] | None:
    source = run(
        ["findmnt", "-n", "-o", "SOURCE", "/"],
        check=False,
        timeout=30,
        die_on_timeout=False,
    ).stdout.strip()
    if not source or not source.startswith("/dev/"):
        return None
    # Btrfs reports the mounted subvolume as /dev/device[/subvolume].
    # Resolve the underlying device before passing it to lsblk.
    source = os.path.realpath(source.split("[", 1)[0])
    p = run(
        ["lsblk", "-s", "-nrpo", "PATH,TYPE", source],
        check=False,
        timeout=30,
        die_on_timeout=False,
    )
    if p.returncode != 0:
        return None
    paths: set[str] = set()
    for line in (p.stdout or "").splitlines():
        fields = line.rsplit(None, 1)
        if len(fields) == 2 and fields[1] == "disk":
            paths.add(os.path.realpath(fields[0]))
    return paths or None


def validate_local_device(requested: str) -> tuple[str, dict[str, Any]]:
    """Validate and describe a local whole disk before writing it."""
    # Resolve symlinks such as /dev/disk/by-path before validating or writing.
    device = os.path.realpath(os.path.expanduser(requested))
    if not os.path.exists(device):
        die(f"local device not found: {requested}")
    kind = run(
        ["lsblk", "-dnpo", "TYPE", device],
        check=False,
        timeout=30,
        die_on_timeout=False,
    ).stdout.strip()
    if kind != "disk":
        die(f"{requested} is not a whole disk (lsblk type: {kind or 'unknown'})")
    root_disks = _root_disk_paths()
    if root_disks is None:
        die("could not determine the running system's root disk; refusing to write")
    if device in root_disks:
        die(f"refusing to overwrite the disk containing this system's root: {device}")
    mounts = _device_mounts(device)
    if mounts:
        die(
            "local device has mounted partitions; unmount them first:\n"
            + "\n".join(f"  {part} -> {mount}" for part, mount in mounts)
        )
    fields = dict(
        re.findall(
            r'(\w+)="([^"]*)"',
            run(
                [
                    "lsblk",
                    "-dnP",
                    "-b",
                    "-o",
                    "NAME,TYPE,SIZE,MODEL,TRAN",
                    device,
                ],
                check=True,
                timeout=30,
            ).stdout,
        )
    )
    fields["NAME"] = Path(device).name
    fields["PATH"] = device
    return device, fields


def _local_partitions(device: str) -> list[dict[str, str]]:
    p = run(
        ["lsblk", "-J", "-o", "PATH,TYPE,FSTYPE", device],
        check=True,
        timeout=30,
    )
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError as e:
        die(f"could not parse lsblk output for {device}: {e}")
    out: list[dict[str, str]] = []

    def visit(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "part" and item.get("path"):
                out.append(
                    {
                        "path": str(item["path"]),
                        "fstype": str(item.get("fstype") or ""),
                    }
                )
            visit(item.get("children"))

    visit(data.get("blockdevices"))
    return out


def _local_fstype(path: str, hinted: str) -> str:
    if hinted:
        return hinted
    return run(
        ["blkid", "-o", "value", "-s", "TYPE", path],
        check=False,
        timeout=30,
        die_on_timeout=False,
    ).stdout.strip()


def _local_decompressor(compression: str) -> str:
    command = {
        "xz": "xz",
        "gzip": "gzip",
        "zstd": "zstd",
    }.get(compression, "")
    if not command or not shutil.which(command):
        die(f"{command or compression} is required for local image handling")
    return command


def _local_raw_size(image_path: Path, compression: str) -> int:
    if compression == "none":
        return image_path.stat().st_size
    command = _local_decompressor(compression)
    reader = subprocess.Popen(
        [command, "-dc", str(image_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if reader.stdout is None:
        die(f"could not decompress {image_path.name}")
    size = 0
    for chunk in iter(lambda: reader.stdout.read(8 * 1024 * 1024), b""):
        size += len(chunk)
    reader.stdout.close()
    rc = reader.wait()
    if rc != 0:
        die(f"decompressing {image_path.name} failed (exit {rc})")
    return size


def verify_image_source(
    image_path: Path, expected_sha256: str, disable_verify: bool
) -> None:
    if disable_verify:
        warn("local image verification disabled")
    elif expected_sha256:
        log(f"verifying {image_path}")
        verify_sha256(image_path, expected_sha256)
    else:
        warn("no local image checksum supplied; writing without verification")


def fetch_remote_image(
    image: ImageInfo,
    cache_dir: Path,
    disable_verify: bool,
) -> Path:
    """Download a remote image into the cache and return the local path.

    A completed download is reused on later runs.  When a checksum is known,
    it is verified before the download is promoted to the cache and the
    checksum is recorded next to it, so an interrupted or stale download is
    never written to the device.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / image.label
    stamp = cache_dir / (image.label + ".sha256")
    if target.is_file() and target.stat().st_size > 0:
        trusted = disable_verify or not image.sha256
        if not trusted and stamp.is_file():
            trusted = (
                stamp.read_text(encoding="utf-8").strip().lower()
                == image.sha256.lower()
            )
        if trusted:
            log(f"using cached {target}")
            return target
        log(f"cached {target} is stale; downloading again")
        target.unlink()
    download = cache_dir / (image.label + ".download")
    download.unlink(missing_ok=True)
    log(f"downloading {image.url}")
    try:
        run(
            [
                "curl",
                "-fL",
                "--retry",
                "3",
                "--retry-delay",
                "5",
                "--connect-timeout",
                "30",
                "--progress-bar",
                "-o",
                str(download),
                image.url,
            ],
            capture=False,
        )
        if disable_verify:
            warn("remote image verification disabled")
        elif image.sha256:
            log(f"verifying {download}")
            verify_sha256(download, image.sha256)
        else:
            warn("no remote image checksum supplied; writing without verification")
        download.replace(target)
        if image.sha256 and not disable_verify:
            stamp.write_text(image.sha256 + "\n", encoding="utf-8")
        else:
            stamp.unlink(missing_ok=True)
    except BaseException:
        download.unlink(missing_ok=True)
        raise
    return target


def write_local_image(
    image_path: Path,
    device: str,
    compression: str,
) -> None:
    raw_size = _local_raw_size(image_path, compression)
    disk_size_text = run(
        _local_privileged_command(["blockdev", "--getsize64", device]),
        timeout=30,
    ).stdout.strip()
    try:
        disk_size = int(disk_size_text)
    except ValueError:
        die(f"could not determine the size of {device}")
    if raw_size <= 0:
        die(f"local image is empty: {image_path}")
    log(f"image: {format_bytes(raw_size)} raw; device: {format_bytes(disk_size)}")
    if raw_size > disk_size:
        die(
            f"image ({raw_size} bytes) is larger than the target device "
            f"({disk_size} bytes)"
        )

    decompressor: subprocess.Popen | None = None
    input_file: Any = None
    source: Any = None
    writer: subprocess.Popen | None = None
    try:
        if compression == "none":
            input_file = open(image_path, "rb")
            source = input_file
        else:
            command = _local_decompressor(compression)
            decompressor = subprocess.Popen(
                [command, "-dc", str(image_path)],
                stdout=subprocess.PIPE,
            )
            if decompressor.stdout is None:
                die(f"could not decompress {image_path.name}")
            source = decompressor.stdout

        log(f"writing {image_path.name} to {device}")
        writer = subprocess.Popen(
            _local_privileged_command(
                [
                    "dd",
                    f"of={device}",
                    "bs=4M",
                    "iflag=fullblock",
                    "oflag=direct",
                    "conv=fsync",
                    "status=progress",
                ]
            ),
            stdin=source,
        )
        if decompressor is not None and decompressor.stdout is not None:
            decompressor.stdout.close()
        writer_rc = writer.wait()
        decompressor_rc = decompressor.wait() if decompressor is not None else 0
    finally:
        if input_file is not None:
            input_file.close()
        if writer is not None and writer.poll() is None:
            writer.terminate()
        if decompressor is not None and decompressor.poll() is None:
            decompressor.terminate()
    if writer_rc != 0:
        die(f"writing {device} failed (dd exit {writer_rc})")
    if decompressor_rc != 0:
        die(f"decompressing {image_path.name} failed (exit {decompressor_rc})")
    # dd already flushed the image: oflag=direct bypasses the page cache and
    # conv=fsync issues the device cache flush.  A system-wide sync here would
    # only wait for unrelated filesystems on the host.
    run(
        _local_privileged_command(["blockdev", "--rereadpt", device]),
        check=False,
        timeout=30,
        die_on_timeout=False,
    )
    if shutil.which("udevadm"):
        run(["udevadm", "settle"], check=False, timeout=30, die_on_timeout=False)


def install_local_payload(stage: Path, device: str) -> None:
    """Mount a freshly-written image and install its first-boot payload."""
    if os.geteuid() != 0:
        run(
            _local_privileged_command(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    LOCAL_PAYLOAD_HELPER,
                    str(stage),
                    device,
                ]
            ),
            capture=False,
        )
        return

    for part, mountpoint in _device_mounts(device):
        run(["umount", mountpoint], check=False, timeout=30, die_on_timeout=False)
    run(
        ["blockdev", "--rereadpt", device],
        check=False,
        timeout=30,
        die_on_timeout=False,
    )
    if shutil.which("udevadm"):
        run(["udevadm", "settle"], check=False, timeout=30, die_on_timeout=False)
    for part, mountpoint in _device_mounts(device):
        run(["umount", mountpoint], check=False, timeout=30, die_on_timeout=False)

    partitions = _local_partitions(device)
    root_part = ""
    boot_part = ""
    for part in partitions:
        fstype = _local_fstype(part["path"], part["fstype"])
        if fstype in ("ext4", "ext3", "ext2", "xfs", "btrfs") and not root_part:
            root_part = part["path"]
        elif fstype in ("vfat", "fat", "fat16", "fat32", "msdos") and not boot_part:
            boot_part = part["path"]
    if not root_part:
        die(f"could not find a Linux root partition on {device}")
    if not boot_part:
        die(f"could not find a FAT boot partition on {device}")

    mount_dir = Path(tempfile.mkdtemp(prefix="iiab-deploy-local."))
    root_dir = mount_dir / "root"
    root_dir.mkdir()
    boot_dir: Path | None = None
    root_mounted = False
    boot_mounted = False
    try:
        run(["mount", "-o", "rw", root_part, str(root_dir)], timeout=60)
        root_mounted = True
        for candidate, markers in (
            (
                root_dir / "boot" / "firmware",
                ("cmdline.txt", "config.txt", "start.elf", "start4.elf"),
            ),
            (
                root_dir / "boot",
                ("cmdline.txt", "config.txt", "start.elf", "start4.elf"),
            ),
            (root_dir / "boot" / "efi", ("EFI",)),
        ):
            candidate.mkdir(parents=True, exist_ok=True)
            mounted = run(
                ["mount", "-o", "rw", boot_part, str(candidate)],
                check=False,
                timeout=60,
                die_on_timeout=False,
            )
            if mounted.returncode != 0:
                continue
            if any((candidate / marker).exists() for marker in markers):
                boot_dir = candidate
                boot_mounted = True
                break
            run(
                ["umount", str(candidate)],
                check=False,
                timeout=60,
                die_on_timeout=False,
            )
        if boot_dir is None:
            die(f"could not identify the boot partition layout on {device}")
        payload = stage / "payload"
        # The stage payload was built by the unprivileged user, and this
        # helper runs as root.  Copying with -a would therefore chown the
        # image's /, /etc, /usr and /var to that user, which makes systemd
        # refuse paths ("Detected unsafe path transition") and breaks
        # services such as php8.4-fpm.  Let the copy create root-owned
        # entries instead; modes and symlinks are still preserved.
        run(
            [
                "cp",
                "-a",
                "--no-preserve=ownership",
                f"{payload}/.",
                f"{root_dir}/",
            ],
            timeout=120,
        )

        cloud = payload / "var/lib/iiab-deploy/cloudinit"
        seed = root_dir / "var/lib/cloud/seed/nocloud"
        seed.mkdir(parents=True, exist_ok=True)
        for name in ("user-data", "meta-data", "network-config"):
            source = cloud / name
            if not source.is_file():
                continue
            shutil.copy2(source, seed / name)
            shutil.copy2(source, boot_dir / name)

        config = root_dir / "var/lib/iiab-deploy/config.env"
        env: dict[str, str] = {}
        if config.is_file():
            for line in config.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    env[key] = value.strip("'\"")
        hostname = env.get("HOSTNAME", "box")
        (root_dir / "etc/hostname").write_text(hostname + "\n", encoding="utf-8")
        hosts = root_dir / "etc/hosts"
        host_text = hosts.read_text(encoding="utf-8") if hosts.is_file() else ""
        host_lines = [
            line for line in host_text.splitlines()
            if not line.lstrip().startswith("127.0.1.1")
        ]
        host_lines.append(f"127.0.1.1\t{hostname}")
        hosts.write_text("\n".join(host_lines) + "\n", encoding="utf-8")
        machine_id = root_dir / "etc/machine-id"
        if machine_id.exists():
            # systemd treats an empty /etc/machine-id as NOT first boot.
            # The literal "uninitialized" marker is what makes
            # ConditionFirstBoot=yes units (SSH host key generation, root
            # filesystem resize, ...) run on the first boot.
            machine_id.write_text("uninitialized\n", encoding="utf-8")
        dbus_machine_id = root_dir / "var/lib/dbus/machine-id"
        if dbus_machine_id.exists() or dbus_machine_id.is_symlink():
            dbus_machine_id.unlink()

        for service in (
            root_dir / "lib/systemd/system/ssh.service",
            root_dir / "usr/lib/systemd/system/ssh.service",
        ):
            if not service.exists():
                continue
            wants = root_dir / "etc/systemd/system/multi-user.target.wants"
            wants.mkdir(parents=True, exist_ok=True)
            link = wants / "ssh.service"
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to("/" + service.relative_to(root_dir).as_posix())
            break

        (root_dir / "boot" / "ssh").touch()
        (boot_dir / "ssh").touch()
        cmdline = boot_dir / "cmdline.txt"
        if cmdline.is_file():
            text = cmdline.read_text(encoding="utf-8").strip()
            # The kernel uses the last console= token for /dev/console.  Remove
            # any tty0/tty1 console, add the serial console if the image has
            # none, then append tty1 last so systemd's boot/job status does not
            # follow the installer to its own VT (tty3).
            text = re.sub(r"\bconsole=tty[01]\b\s*", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            if not any(
                token.startswith(
                    ("console=ttyS", "console=ttyAMA", "console=serial")
                )
                for token in text.split()
            ):
                text += " console=ttyS0,115200"
            text += " console=tty1"
            cmdline.write_text(text + "\n", encoding="utf-8")
        sync_filesystem(root_dir)
        if boot_dir is not None and boot_mounted:
            sync_filesystem(boot_dir)
    finally:
        if boot_mounted:
            run(
                ["umount", str(boot_dir)],
                check=False,
                timeout=60,
                die_on_timeout=False,
            )
        if root_mounted:
            run(
                ["umount", str(root_dir)],
                check=False,
                timeout=60,
                die_on_timeout=False,
            )
        shutil.rmtree(mount_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Embedded remote payloads
# ---------------------------------------------------------------------------

# Keep getty off the console while the install is pending.  A
# ConditionPathExists= drop-in means systemd never starts the getty in the
# first place, so the boot log stays visible.  Conflicts= would not work:
# systemd resolves it when it builds the boot transaction, before it evaluates
# ConditionPathExists=, so it stops getty even on boots that skip the install.
FIRSTBOOT_GETTY_DROPIN = r'''[Unit]
# The first-boot install owns the console while this marker exists; its output
# is the useful log.  The installer renames the marker to "attempted" as its
# first action, and later boots do not recreate it, so getty starts normally
# after success and after failure.
ConditionPathExists=!/var/lib/iiab-deploy/pending
'''
# Only the screens the installer uses get the VT condition: tty1 keeps
# systemd's boot/job status, tty3 shows the install log and tty4 the pager.
# tty2 and tty5..6 stay free, so Ctrl+Alt+F2 gives a login prompt after a
# failed install without covering the log on tty3.
FIRSTBOOT_GETTY_DROPIN_UNITS = (
    "getty@tty1.service",
    "getty@tty3.service",
    "getty@tty4.service",
    "serial-getty@.service",
)

FIRSTBOOT_UNIT = r'''[Unit]
Description=IIAB deploy first-boot install
Wants=network-online.target cloud-final.service
After=cloud-final.service network-online.target
# getty is held off the console by a condition drop-in while the install is
# pending (see FIRSTBOOT_GETTY_DROPIN); do not add Conflicts= here for the
# same reason.
ConditionPathExists=!/var/lib/iiab-deploy/attempted
ConditionPathExists=!/var/lib/iiab-deploy/done
ConditionPathExists=!/var/lib/iiab-deploy/failed

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/iiab-deploy-firstboot
# The script copies its output to the actual local consoles itself (HDMI and
# the real serial UART), so systemd only needs to keep the journal copy.
StandardOutput=journal
StandardError=journal
TimeoutStartSec=0
RemainAfterExit=yes

[Install]
# cloud-final.service is ordered After=multi-user.target on Raspberry Pi
# OS.  Being WantedBy=multi-user.target with After=cloud-final.service
# therefore creates an ordering cycle, and systemd deletes this unit's start
# job to break it (so the install never runs).  cloud-init.target is the
# synchronization point that is itself after multi-user/cloud-final.
WantedBy=cloud-init.target
'''

FIRSTBOOT_SH = r'''#!/bin/bash
# IIAB deploy first-boot installer.
#
# This runs from iiab-deploy-firstboot.service after cloud-init and installs
# IIAB from the requested PR, then runs the PR's changed roles.
set -uo pipefail

CONF=/var/lib/iiab-deploy/config.env
STATE_DIR=/var/lib/iiab-deploy
LOG_DIR=/var/log/iiab-deploy
mkdir -p "$STATE_DIR" "$LOG_DIR"
# Claim the pending marker first.  Its absence is what allows getty to start
# on later boots, and the rename happens before this install writes anything,
# so a failed attempt never leaves getty disabled.
if [ -f "$STATE_DIR/pending" ]; then
    mv -f "$STATE_DIR/pending" "$STATE_DIR/attempted"
else
    : > "$STATE_DIR/attempted"
fi
LOG="$LOG_DIR/firstboot.log"
touch "$LOG"

# The firmware role touches /tmp/.fw_modified even when nothing changed, so
# compare the actual firmware links instead of trusting that marker.
FIRMWARE_LINKS_BEFORE="$STATE_DIR/firmware.links.before"
FIRMWARE_LINKS_AFTER="$STATE_DIR/firmware.links.after"
snapshot_firmware_links() {
    find /lib/firmware/cypress -maxdepth 1 -type l -printf '%f -> %l\n' \
        2>/dev/null | sort > "$1" || true
}
snapshot_firmware_links "$FIRMWARE_LINKS_BEFORE"

# Show the install on a dedicated VT instead of tty1.  The payload pins
# /dev/console to tty1, so systemd keeps printing its boot/job status there
# while this script owns tty3.  The next VT runs a pager over the log for
# scrollback.  A serial console still receives both streams (they are one
# character device); use tty1/tty3 on a local display to keep them apart.
INSTALL_VT="${IIAB_DEPLOY_VT:-3}"
INSTALL_TTY="/dev/tty$INSTALL_VT"
PAGER_VT=$((INSTALL_VT + 1))
PAGER_TTY="/dev/tty$PAGER_VT"
CONSOLES=()
HAS_INSTALL_VT=0
HAS_PAGER=0
LOGIN_RESTORED=0

if [ -c "$INSTALL_TTY" ]; then
    CONSOLES+=("$INSTALL_TTY")
    HAS_INSTALL_VT=1
elif [ -c /dev/tty1 ]; then
    # No spare VT: fall back to tty1 and skip the pager.
    INSTALL_VT=1
    INSTALL_TTY=/dev/tty1
    PAGER_TTY=""
    CONSOLES+=(/dev/tty1)
    HAS_INSTALL_VT=1
fi
for tty in $(cat /sys/class/tty/console/active 2>/dev/null || true); do
    case "$tty" in
        tty[0-9]*) continue ;;
    esac
    if [ -c "/dev/$tty" ]; then
        CONSOLES+=("/dev/$tty")
    fi
done

console_unit() {
    case "$1" in
        /dev/tty[0-9]*) echo "getty@${1#/dev/}.service" ;;
        *) echo "serial-getty@${1#/dev/}.service" ;;
    esac
}

for dev in "${CONSOLES[@]}"; do
    systemctl stop "$(console_unit "$dev")" 2>/dev/null || true
    printf '\033[2J\033[H' > "$dev" 2>/dev/null || true
done

# Called on a successful install when no reboot is needed, so the console
# does not stay on the install log forever.  The second of delay lets the
# final log lines drain through tee before getty takes the screen.
restore_console_logins() {
    if [ "${#CONSOLES[@]}" -eq 0 ]; then
        return
    fi
    for dev in "${CONSOLES[@]}"; do
        ( sleep 1; systemctl start "$(console_unit "$dev")" ) \
            >/dev/null 2>&1 &
    done
    LOGIN_RESTORED=1
}

# The install stopped these timers for this boot (a freshly written image
# replays them all at once).  Start them again when no reboot will do it.
restore_periodic_timers() {
    systemctl start \
        apt-daily.timer apt-daily-upgrade.timer \
        man-db.timer plocate-updatedb.timer fstrim.timer e2scrub_all.timer \
        2>/dev/null || true
}

login_hint() {
    echo
    if [ "$HAS_INSTALL_VT" = "1" ]; then
        echo "Install log: tty$INSTALL_VT; login: Ctrl+Alt+F2 (tty2)."
        echo "systemd boot/job status stays on tty1 (Ctrl+Alt+F1)."
        if [ "$HAS_PAGER" = "1" ]; then
            echo "Scrollback: Ctrl+Alt+F$PAGER_VT (less +F on the log)."
        fi
    fi
    if [ "$LOGIN_RESTORED" = "1" ]; then
        echo "A login prompt is active on tty$INSTALL_VT."
    else
        echo "A login prompt returns on this console after the next boot."
    fi
}
trap login_hint EXIT

# tee adds a log file that can be followed over SSH, and mirrors the install
# to the local consoles.  tee's own stdout still goes to the journal.
if [ "${#CONSOLES[@]}" -gt 0 ]; then
    if command -v stdbuf >/dev/null 2>&1; then
        exec > >(stdbuf -oL -eL tee -a "$LOG" "${CONSOLES[@]}") 2>&1
    else
        exec > >(tee -a "$LOG" "${CONSOLES[@]}") 2>&1
    fi
elif command -v stdbuf >/dev/null 2>&1; then
    exec > >(stdbuf -oL -eL tee -a "$LOG") 2>&1
else
    exec > >(tee -a "$LOG") 2>&1
fi

# Paging the live install through a pipe would let a quit in less tear down
# the install with SIGPIPE.  Follow the log file from a separate VT instead:
# the install keeps running even if the pager exits, and less keeps scrollback.
if [ "$HAS_INSTALL_VT" = "1" ] && [ -n "$PAGER_TTY" ] && [ -c "$PAGER_TTY" ] &&
    command -v less >/dev/null 2>&1 && command -v setsid >/dev/null 2>&1; then
    systemctl stop "$(console_unit "$PAGER_TTY")" 2>/dev/null || true
    printf '\033[2J\033[H' > "$PAGER_TTY" 2>/dev/null || true
    setsid sh -c 'exec less +F "$1" <"$2" >"$2" 2>&1' _ "$LOG" "$PAGER_TTY" &
    HAS_PAGER=1
fi
if [ "$HAS_INSTALL_VT" = "1" ] && command -v chvt >/dev/null 2>&1; then
    chvt "$INSTALL_VT" 2>/dev/null || true
fi

if [ ! -f "$CONF" ]; then
    echo "FATAL: missing $CONF"
    exit 1
fi
# shellcheck disable=SC1090
. "$CONF"

START=$(date -Is)
export START
INSTALL_RC=""
ADMIN_CONSOLE_RC=""
ROLES_RC=""
MODULE_RC=""
RESULT="$STATE_DIR/result.json"
STATE_FILE=""
FAILED=0
REBOOTING=0
REBOOT_STATUS=""
REBOOT_REASON=""

section() { echo; echo "===== IIAB_DEPLOY: $* ====="; }

fail() {
    FAILED=1
    echo "ERROR: $*"
}

write_result() {
    STATUS="$1"
    FINISHED=$(date -Is)
    export START STATUS FINISHED PR_REPO PR_NUMBER PR_NUMBERS PR_TITLE PR_URL PR_URLS
    export PR_REF PR_REFS PR_HEAD_SHA PR_HEAD_SHAS
    export PROFILE HOSTNAME ROLES ROLES_AUTO ROLES_OVERRIDE ADMIN_CONSOLE
    export ADMIN_CONSOLE_REF ADMIN_CONSOLE_REFS INSTALL_RC
    export ADMIN_CONSOLE_RC
    export ROLES_RC MODULE_RC LOG FAILED STATE_FILE
    export REBOOT_STATUS REBOOT_REASON
    python3 - "$RESULT" <<'PY' || true
import json, os, sys

def as_int(name):
    value = os.environ.get(name, "").strip()
    try:
        return int(value)
    except ValueError:
        return None

def as_json(name, default):
    try:
        return json.loads(os.environ.get(name, ""))
    except (TypeError, json.JSONDecodeError):
        return default

data = {
    "status": os.environ.get("STATUS"),
    "started": os.environ.get("START", ""),
    "finished": os.environ.get("FINISHED", ""),
    "pr_repo": os.environ.get("PR_REPO"),
    "pr_number": os.environ.get("PR_NUMBER"),
    "pr_numbers": as_json("PR_NUMBERS", []),
    "pr_title": os.environ.get("PR_TITLE"),
    "pr_url": os.environ.get("PR_URL"),
    "pr_urls": as_json("PR_URLS", []),
    "pr_ref": os.environ.get("PR_REF"),
    "pr_sha": os.environ.get("PR_HEAD_SHA"),
    "profile": os.environ.get("PROFILE"),
    "hostname": os.environ.get("HOSTNAME"),
    "roles": os.environ.get("ROLES", "").split(),
    "roles_auto": os.environ.get("ROLES_AUTO", "").split(),
    "roles_override": os.environ.get("ROLES_OVERRIDE") == "1",
    "admin_console": os.environ.get("ADMIN_CONSOLE", "1") == "1",
    "admin_console_ref": os.environ.get("ADMIN_CONSOLE_REF", ""),
    "admin_console_refs": os.environ.get("ADMIN_CONSOLE_REFS", "").split(),
    "install_rc": as_int("INSTALL_RC"),
    "admin_console_rc": as_int("ADMIN_CONSOLE_RC"),
    "roles_rc": as_int("ROLES_RC"),
    "module_tests_rc": as_int("MODULE_RC"),
    "log": os.environ.get("LOG"),
    "state_file": os.environ.get("STATE_FILE", ""),
    "reboot": os.environ.get("REBOOT_STATUS", ""),
    "reboot_reason": os.environ.get("REBOOT_REASON", ""),
}
with open(sys.argv[1], "w") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
PY
    sync
}

finish() {
    status="$1"
    write_result "$status"
    if [ "$status" = "success" ]; then
        : > "$STATE_DIR/done"
    else
        : > "$STATE_DIR/failed"
    fi
    sync
    echo "IIAB_DEPLOY_DONE status=$status"
}

on_exit() {
    rc=$?
    if [ ! -f "$STATE_DIR/done" ] && [ ! -f "$STATE_DIR/failed" ]; then
        finish failed
    fi
    # A reboot starts the periodic timers again; without one, do it here.
    # On failure the log stays on tty3, and Ctrl+Alt+F2 gives a login prompt.
    if [ "$REBOOTING" != "1" ]; then
        restore_periodic_timers
        if [ -f "$STATE_DIR/failed" ]; then
            echo
            echo "IIAB deploy failed. Log: $LOG"
            echo "Retry: rm -f $STATE_DIR/attempted $STATE_DIR/failed && systemctl start iiab-deploy-firstboot"
        fi
        login_hint
    fi
    # Report failure to systemd too: with RemainAfterExit=yes a failed deploy
    # must not leave the unit looking active/successful.
    if [ -f "$STATE_DIR/failed" ]; then
        exit 1
    fi
    exit "$rc"
}
trap on_exit EXIT

section "Starting IIAB deploy"
echo "PR:          $PR_URL"
if [ -n "${PR_NUMBERS:-}" ] && [[ "$PR_NUMBERS" == *,* ]]; then
    echo "PRs:         $PR_NUMBERS"
fi
echo "Ref:         $PR_REF"
echo "Profile:     $PROFILE"
echo "Hostname:    $HOSTNAME"
echo "Roles:       ${ROLES:-<none>}"
echo "Auto roles:  ${ROLES_AUTO:-<none>}"
echo "Override:    $ROLES_OVERRIDE"
echo "Admin Console: $([ "${ADMIN_CONSOLE:-1}" = "1" ] && echo enabled || echo disabled)"
echo "Admin Console ref: ${ADMIN_CONSOLE_REF:-default branch}"
echo "Started:     $START"

export DEBIAN_FRONTEND=noninteractive
# apt-listchanges has no reader in a headless install.  Its pager frontend
# also makes it read changelogs and, on first boot, populate its database in
# the background (20s of CPU on a Pi 500).
export APT_LISTCHANGES_FRONTEND=none
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME=/root

# systemd can hand over a locale that was never generated (Raspberry Pi OS
# puts en_GB.UTF-8 in the manager environment while only generating en_US).
# Python then fails in setlocale() and every Ansible command aborts with
# "could not initialize the preferred locale".  Fall back to a UTF-8 locale
# that exists.
current_locale="${LC_ALL:-${LC_CTYPE:-${LANG:-C}}}"
current_locale_norm=$(
    printf '%s' "$current_locale" | tr '[:upper:]' '[:lower:]' | tr -d '_-'
)
if ! locale -a 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -d '_-' |
    grep -qxF "$current_locale_norm"; then
    echo "WARNING: locale $current_locale is not generated; using C.UTF-8"
    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8
fi

section "Waiting for the network"
for _ in $(seq 1 60); do
    getent hosts github.com >/dev/null 2>&1 && break
    sleep 5
done
if ! getent hosts github.com >/dev/null 2>&1; then
    echo "WARNING: github.com is not resolvable; the install may fail"
fi

# A fresh boot can start before NTP corrects a stale saved clock.  apt then
# rejects repository signatures that are "not live yet", so wait a few seconds
# for the clock to catch up before touching apt.  The payload timestamp is a
# lower bound taken from the clock at deploy time, when it was still correct.
clock_is_plausible() {
    now=$(date +%s)
    payload_ts=$(stat -c %Y "$0" 2>/dev/null || echo 0)
    if [ "$payload_ts" -gt 0 ] && [ "$now" -ge $((payload_ts - 300)) ]; then
        return 0
    fi
    [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ]
}

section "Waiting for the clock"
for _ in $(seq 1 30); do
    clock_is_plausible && break
    sleep 1
done
if clock_is_plausible; then
    echo "Clock: $(date -Is)"
else
    echo "WARNING: clock is still behind; apt may reject repository signatures"
fi

# Timers whose last run is older than their schedule fire during boot.  A
# newly written image always has that problem, and their work (apt downloads,
# man-db, plocate, fstrim, e2scrub) competes with the install for CPU and the
# apt lock.  Stop the timers for this boot; they stay enabled for later boots.
section "Quieting periodic maintenance"
systemctl stop \
    apt-daily.timer apt-daily-upgrade.timer apt-listchanges.timer \
    man-db.timer plocate-updatedb.timer fstrim.timer e2scrub_all.timer \
    2>/dev/null || true
systemctl stop apt-listchanges.service 2>/dev/null || true

# dpkg's man-db trigger rebuilds the whole index whenever a package is
# installed.  The appliance does not use man pages, so make the trigger a
# no-op before anything installs a package.
if [ -e /var/lib/man-db/auto-update ]; then
    echo "Disabling man-db index rebuilds"
    rm -f /var/lib/man-db/auto-update
fi

if command -v cloud-init >/dev/null 2>&1; then
    timeout 300 cloud-init status --wait >/dev/null 2>&1 || true
fi

apt_get_update() {
    apt-get update -y && return 0
    echo "WARNING: apt-get update failed; retrying in 5s"
    sleep 5
    apt-get update -y
}

# The image already contains everything in this list.  Asking apt to reinstall
# it costs a full index update and a man-db rebuild (47s on a Pi 500), so only
# pass apt the packages that are actually missing.
BASE_PACKAGES="git curl ca-certificates python3 python3-pip tmux e2fsprogs cloud-guest-utils"
MISSING_PACKAGES=()
for pkg in $BASE_PACKAGES; do
    if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null |
        grep -q 'install ok installed'; then
        MISSING_PACKAGES+=("$pkg")
    fi
done

if [ "${#MISSING_PACKAGES[@]}" -eq 0 ]; then
    section "Base packages already installed"
else
    section "Installing base packages: ${MISSING_PACKAGES[*]}"
    apt_get_update || fail "apt-get update failed"
    apt-get install -y --no-install-recommends "${MISSING_PACKAGES[@]}" || \
        fail "some base packages could not be installed"
fi

# An attachable read-only viewer over SSH, after tmux is installed.  The
# install itself stays in the systemd unit, so losing SSH never interrupts it.
if command -v tmux >/dev/null 2>&1; then
    tmux kill-session -t iiab-deploy 2>/dev/null || true
    tmux new-session -d -s iiab-deploy "tail -n +1 -F '$LOG'" 2>/dev/null || true
elif command -v screen >/dev/null 2>&1; then
    screen -dmS iiab-deploy tail -n +1 -F "$LOG" 2>/dev/null || true
elif command -v abduco >/dev/null 2>&1; then
    abduco -n iiab-deploy tail -n +1 -F "$LOG" 2>/dev/null || true
fi

section "Growing the root filesystem"
ROOT_SRC=$(findmnt -no SOURCE / 2>/dev/null || true)
if [ -n "$ROOT_SRC" ]; then
    DISK_NAME=$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -1 || true)
    PARTNUM=$(cat "/sys/class/block/$(basename "$ROOT_SRC")/partition" 2>/dev/null || true)
    if [ -n "$DISK_NAME" ] && [ -n "$PARTNUM" ]; then
        growpart "/dev/$DISK_NAME" "$PARTNUM" 2>/dev/null || true
        resize2fs "$ROOT_SRC" 2>/dev/null || true
    fi
fi
df -h / /var 2>/dev/null || true

if [ "$PROFILE" = "rpi" ] && [ "${RPI_UPGRADE:-0}" = "1" ]; then
    section "Raspberry Pi OS preparation"
    apt-get -y full-upgrade || fail "apt-get full-upgrade failed"
    apt-get -y remove 'libcamera*' || true
    apt-get -y autoremove || true
fi

section "Cloning $PR_REPO"
# A freshly imaged system has no Git identity, but merging more than one PR
# needs a committer for the merge commits.  Set one up front so both the IIAB
# and Admin Console merges below work.
git config --global user.name "iiab-deploy"
git config --global user.email "iiab-deploy@localhost"
rm -rf /opt/iiab/iiab
mkdir -p /opt/iiab
if ! git clone --progress "https://github.com/$PR_REPO.git" /opt/iiab/iiab; then
    fail "git clone failed"
    finish failed
    exit 1
fi
cd /opt/iiab/iiab || {
    fail "cannot cd to /opt/iiab/iiab"
    finish failed
    exit 1
}

read -r -a PR_REFS_LIST <<< "${PR_REFS:-$PR_REF}"
read -r -a PR_REF_HEADS_LIST <<< "${PR_REF_HEADS:-$PR_REF_HEAD}"
read -r -a PR_HEAD_SHAS_LIST <<< "${PR_HEAD_SHAS:-$PR_HEAD_SHA}"
if [ "${#PR_REFS_LIST[@]}" -eq 0 ]; then
    fail "no IIAB PR refs were supplied"
    finish failed
    exit 1
fi
for i in "${!PR_REFS_LIST[@]}"; do
    FETCHED=0
    for ref in "${PR_REFS_LIST[$i]}" \
        "${PR_REF_HEADS_LIST[$i]:-}" "${PR_HEAD_SHAS_LIST[$i]:-}"; do
        [ -n "$ref" ] || continue
        if git fetch --progress origin "$ref"; then
            FETCHED=1
            break
        fi
    done
    if [ "$FETCHED" != "1" ]; then
        fail "could not fetch any ref for IIAB PR ${PR_NUMBERS:-$PR_NUMBER}"
        finish failed
        exit 1
    fi
    if [ "$i" -eq 0 ]; then
        if ! git checkout --detach FETCH_HEAD; then
            fail "git checkout failed"
            finish failed
            exit 1
        fi
    elif ! git merge --no-edit --no-ff FETCH_HEAD; then
        fail "could not merge IIAB PR ${PR_NUMBERS:-$PR_NUMBER}"
        finish failed
        exit 1
    fi
done
git log -1 --oneline

section "Configuring local_vars.yml (tiny profile)"
mkdir -p /etc/iiab
cp vars/local_vars_tiny.yml /etc/iiab/local_vars.yml
sed -i "s|^iiab_hostname:.*|iiab_hostname: $HOSTNAME|" /etc/iiab/local_vars.yml
set_iiab_var() {
    key="$1"
    value="$2"
    if grep -qE "^${key}:" /etc/iiab/local_vars.yml; then
        sed -i -E "s|^${key}:.*|${key}: ${value}|" /etc/iiab/local_vars.yml
    else
        echo "${key}: ${value}" >> /etc/iiab/local_vars.yml
    fi
}
if [ "${ADMIN_CONSOLE:-1}" = "1" ]; then
    set_iiab_var admin_console_install True
    set_iiab_var admin_console_enabled True
else
    set_iiab_var admin_console_install False
    set_iiab_var admin_console_enabled False
fi
if [ "$PROFILE" = "rpi" ]; then
    if grep -qE '^rpi_image:' /etc/iiab/local_vars.yml; then
        sed -i -E 's|^rpi_image:.*|rpi_image: True|' /etc/iiab/local_vars.yml
    else
        echo 'rpi_image: True' >> /etc/iiab/local_vars.yml
    fi
fi
if [ -n "${PIN_IP:-}" ]; then
    sed -i "s|^wan_ip:.*|wan_ip: $PIN_IP|" /etc/iiab/local_vars.yml
    [ -n "${PIN_NETMASK:-}" ] && sed -i "s|^wan_netmask:.*|wan_netmask: $PIN_NETMASK|" /etc/iiab/local_vars.yml
    [ -n "${PIN_GATEWAY:-}" ] && sed -i "s|^wan_gateway:.*|wan_gateway: $PIN_GATEWAY|" /etc/iiab/local_vars.yml
    [ -n "${PIN_DNS:-}" ] && sed -i "s|^wan_nameserver:.*|wan_nameserver: $PIN_DNS|" /etc/iiab/local_vars.yml
    echo "Pinned IIAB WAN address: $PIN_IP $PIN_NETMASK via ${PIN_GATEWAY:-?}"
fi
grep -E '^(iiab_hostname|admin_console_install|admin_console_enabled|wan_ip|wan_netmask|wan_gateway):' /etc/iiab/local_vars.yml || true

ansible_version_ready() {
    required=$(
        sed -n 's/^GOOD_VER=\([^[:space:]]*\).*/\1/p' scripts/ansible 2>/dev/null |
            head -1
    )
    [ -n "$required" ] || return 1
    current=$(ansible --version 2>/dev/null |
        sed -n '1s/.*\[core \([0-9][0-9.]*\)\].*/\1/p')
    [ -n "$current" ] || return 1
    [ "$(printf '%s\n%s\n' "$required" "$current" | sort -V | head -1)" = "$required" ]
}

ansible_collections_ready() {
    [ -f collections.yml ] || return 1
    installed=$(ansible-galaxy collection list 2>/dev/null) || return 1
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        printf '%s\n' "$installed" | grep -qF "$name" || return 1
    done < <(
        sed -n 's/^[[:space:]]*-[[:space:]]*name:[[:space:]]*\([^[:space:]#]*\).*/\1/p' \
            collections.yml
    )
}

# The IIAB images already ship a suitable Ansible and the collections it
# needs.  scripts/ansible still runs apt, rewrites the venv, and downloads all
# collections again with --force-with-deps, which took 90s here.  Skip it when
# the installed version and every collection in collections.yml are present.
if command -v ansible-playbook >/dev/null 2>&1 &&
    ansible_version_ready && ansible_collections_ready; then
    section "Ansible and required collections already installed"
else
    section "Installing Ansible"
    if ! scripts/ansible; then
        if command -v ansible-playbook >/dev/null 2>&1; then
            echo "WARNING: scripts/ansible failed but ansible-playbook exists; continuing"
        else
            fail "scripts/ansible failed"
            finish failed
            exit 1
        fi
    fi
fi

section "Running iiab-install $IIAB_INSTALL_ARGS"
# shellcheck disable=SC2086  # IIAB_INSTALL_ARGS is a deliberate argument list
./iiab-install $IIAB_INSTALL_ARGS
INSTALL_RC=$?
echo "iiab-install exit code: $INSTALL_RC"
if [ "$INSTALL_RC" -ne 0 ]; then
    fail "iiab-install failed"
fi

if [ -n "$(printf '%s' "${ROLES:-}" | tr -d '[:space:]')" ]; then
    section "Running changed roles: $ROLES"
    for role in $ROLES; do
        case "$role" in
            [0-9]-*) continue ;;
        esac
        case "$role" in
            iiab-admin) var=iiab_admin ;;
            calibre-web) var=calibreweb ;;
            osm-vector-maps) var=osm_vector_maps ;;
            *) var=$(printf '%s' "$role" | tr '-' '_') ;;
        esac
        for suffix in install enabled; do
            key="${var}_${suffix}"
            if grep -qE "^${key}:" /etc/iiab/local_vars.yml; then
                sed -i -E "s|^${key}:.*|${key}: True|" /etc/iiab/local_vars.yml
            else
                echo "${key}: True" >> /etc/iiab/local_vars.yml
            fi
        done
    done

    export ANSIBLE_LOG_PATH="$LOG_DIR/ansible-roles.log"
    # runrole-base.yml already starts with 0-init, so do not append it again.
    RUN_ROLES=()
    for role in $ROLES; do
        [ "$role" = "0-init" ] && continue
        RUN_ROLES+=("$role")
    done
    # Current IIAB provides ./runrole (which accepts several roles, applies
    # local_vars.yml, and tracks state).  Images from before "simplify
    # runroles" only ship runroles-base.yml, so keep that as a fallback.
    # --add is needed for stage roles (7-edu-apps, 9-local-addons, ...) and any
    # role whose install prefix is not in local_vars.yml. Newer runrole persists
    # <prefix>_install by default; older runrole applies it for this run only.
    # The loop above already writes both <prefix>_install and <prefix>_enabled,
    # so either behavior keeps the desired state and starts the service.
    if [ "${#RUN_ROLES[@]}" -eq 0 ] && [ -f runrole-base.yml ]; then
        ansible-playbook -i ansible_hosts runrole-base.yml --connection=local
        ROLES_RC=$?
    elif [ -x ./runrole ] && [ -f runrole-base.yml ]; then
        ./runrole --yes --add "${RUN_ROLES[@]}"
        ROLES_RC=$?
    elif [ -f runroles-base.yml ]; then
        TMP_PLAY=/opt/iiab/iiab/iiab-deploy-runroles.yml
        cp runroles-base.yml "$TMP_PLAY" || \
            fail "could not copy runroles-base.yml"
        for role in "${RUN_ROLES[@]}"; do
            printf '    - { role: %s }\n' "$role" >> "$TMP_PLAY"
        done
        ansible-playbook -i ansible_hosts "$TMP_PLAY" --connection=local
        ROLES_RC=$?
        rm -f "$TMP_PLAY"
    else
        ROLES_RC=1
        fail "neither ./runrole nor runroles-base.yml exists"
    fi
    echo "changed-role exit code: $ROLES_RC"
    [ "$ROLES_RC" -eq 0 ] || fail "changed roles failed"
fi

if [ "${RUN_MODULE_TESTS:-0}" = "1" ] && [ -f modules/tests/get_curl.yml ]; then
    section "Running changed module tests"
    ANSIBLE_LIBRARY=modules ansible-playbook -i localhost, modules/tests/get_curl.yml
    MODULE_RC=$?
    echo "module test exit code: $MODULE_RC"
    [ "$MODULE_RC" -eq 0 ] || fail "module tests failed"
fi

if [ "${ADMIN_CONSOLE:-1}" = "1" ]; then
    section "Installing IIAB Admin Console"
    rm -rf /opt/iiab/iiab-admin-console
    if git clone --progress \
        "https://github.com/iiab/iiab-admin-console.git" \
        /opt/iiab/iiab-admin-console; then
        ADMIN_CONSOLE_RC=0
        read -r -a ADMIN_CONSOLE_REFS_LIST <<< \
            "${ADMIN_CONSOLE_REFS:-${ADMIN_CONSOLE_REF:-}}"
        ADMIN_CONSOLE_FETCH_ARGS=()
        if [ "${#ADMIN_CONSOLE_REFS_LIST[@]}" -eq 1 ]; then
            ADMIN_CONSOLE_FETCH_ARGS=(--depth=1)
        fi
        for i in "${!ADMIN_CONSOLE_REFS_LIST[@]}"; do
            if ! git -C /opt/iiab/iiab-admin-console fetch \
                "${ADMIN_CONSOLE_FETCH_ARGS[@]}" origin \
                "${ADMIN_CONSOLE_REFS_LIST[$i]}"; then
                ADMIN_CONSOLE_RC=1
                fail "could not fetch Admin Console ref ${ADMIN_CONSOLE_REFS_LIST[$i]}"
                break
            fi
            if [ "$i" -eq 0 ]; then
                if ! git -C /opt/iiab/iiab-admin-console checkout --detach \
                    FETCH_HEAD; then
                    ADMIN_CONSOLE_RC=1
                    fail "could not checkout Admin Console PR"
                    break
                fi
            elif ! git -C /opt/iiab/iiab-admin-console merge \
                --no-edit --no-ff FETCH_HEAD; then
                ADMIN_CONSOLE_RC=1
                fail "could not merge Admin Console PRs"
                break
            fi
        done
        if [ "$ADMIN_CONSOLE_RC" -eq 0 ]; then
            if cd /opt/iiab/iiab-admin-console && ./install; then
                :
            else
                ADMIN_CONSOLE_RC=$?
                fail "iiab-admin-console install failed"
            fi
        fi
    else
        ADMIN_CONSOLE_RC=$?
        fail "git clone of iiab-admin-console failed"
    fi
    cd /opt/iiab/iiab || {
        fail "cannot return to /opt/iiab/iiab"
        finish failed
        exit 1
    }
fi

# Record the final state for inspection.  Expected-state comparison belongs to
# CI's image builds: they start from a known profile, while a deploy layers the
# tiny profile on top of whatever image the target booted, so the base image's
# already-installed apps (which IIAB cannot uninstall) would look like a diff.
section "Recording IIAB state"
if [ -f /etc/iiab/iiab_state.yml ]; then
    cp /etc/iiab/iiab_state.yml "$LOG_DIR/state.yml"
    STATE_FILE="$LOG_DIR/state.yml"
    echo "State file: $STATE_FILE"
fi

section "IIAB summary"
if command -v iiab-summary >/dev/null 2>&1; then
    iiab-summary || true
fi

if [ "$FAILED" -ne 0 ]; then
    finish failed
else
    # Let the firmware check settle its top-level links before comparing, so a
    # link it changes asynchronously is still attributed to this install.
    systemctl start iiab-check-firmware.service 2>/dev/null || true
    snapshot_firmware_links "$FIRMWARE_LINKS_AFTER"
    reboot_reason() {
        if [ -f /run/reboot-required ] || [ -f /var/run/reboot-required ]; then
            echo "/run/reboot-required"
            return 0
        fi
        if ! cmp -s "$FIRMWARE_LINKS_BEFORE" "$FIRMWARE_LINKS_AFTER"; then
            echo "Wi-Fi firmware links changed"
            return 0
        fi
        if grep -q '^HOSTAPD_ENABLED=True' /etc/iiab/iiab.env 2>/dev/null &&
            ! systemctl is-active --quiet hostapd; then
            echo "hostapd (Wi-Fi hotspot) is not active"
            return 0
        fi
        return 1
    }

    case "${INSTALL_REBOOT:-auto}" in
        always)
            REBOOT_STATUS="rebooting"
            REBOOT_REASON="--reboot=always"
            ;;
        never)
            if reason=$(reboot_reason); then
                REBOOT_STATUS="skipped"
                REBOOT_REASON="$reason"
                echo "Reboot recommended ($reason), but --reboot=never was requested"
            else
                REBOOT_STATUS="not-needed"
            fi
            ;;
        *)
            if reason=$(reboot_reason); then
                REBOOT_STATUS="rebooting"
                REBOOT_REASON="$reason"
            else
                REBOOT_STATUS="not-needed"
            fi
            ;;
    esac

    finish success
    if [ "$REBOOT_STATUS" = "rebooting" ]; then
        echo "Rebooting to activate changes: $REBOOT_REASON"
        if command -v systemctl >/dev/null 2>&1; then
            if systemctl reboot; then
                REBOOTING=1
            else
                echo "WARNING: automatic reboot failed; reboot the target manually"
                REBOOT_STATUS="failed"
            fi
        elif reboot; then
            REBOOTING=1
        else
            echo "WARNING: automatic reboot failed; reboot the target manually"
            REBOOT_STATUS="failed"
        fi
    else
        echo "No reboot required; leaving the installed services running."
        restore_console_logins
    fi
fi
'''

REMOTE_SETUP_SH = r'''#!/bin/bash
# Runs on the target as root, before kexec.  It prepares an initramfs that
# writes the new image and injects the first-boot payload.
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck disable=SC1091
source ./config.env

log() { printf '\n[iiab-deploy] %s\n' "$*"; }
die() { printf '\n[iiab-deploy] FATAL: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "remote setup must run as root"
[ -b "$TARGET_DISK" ] || die "target disk $TARGET_DISK not found"

export DEBIAN_FRONTEND=noninteractive
missing=0
for c in curl gzip xz zstd cpio tar sha256sum kexec blockdev blkid depmod wget; do
    command -v "$c" >/dev/null 2>&1 || missing=1
done
command -v unmkinitramfs >/dev/null 2>&1 || missing=1
if [ "${NETBURN:-0}" = "0" ] && [ "${IMAGE_COMPRESSION:-none}" = "qcow2" ]; then
    command -v qemu-img >/dev/null 2>&1 || missing=1
fi
if [ "$missing" -eq 1 ]; then
    log "Installing host-side dependencies"
    apt-get update -y
    apt-get install -y --no-install-recommends \
        kexec-tools initramfs-tools cpio gzip xz-utils zstd curl wget \
        iproute2 ca-certificates util-linux kmod || die "apt-get install failed"
    if [ "${NETBURN:-0}" = "0" ] && [ "${IMAGE_COMPRESSION:-none}" = "qcow2" ]; then
        apt-get install -y --no-install-recommends qemu-utils || \
            die "apt-get install qemu-utils failed"
    fi
fi
command -v unmkinitramfs >/dev/null 2>&1 || \
    die "unmkinitramfs is required (install initramfs-tools)"

KVER=$(uname -r)
MACHINE=$(uname -m)
RPI_KERNEL_PREF=""
case "$MACHINE" in
    aarch64|arm64)
        if grep -qa 'bcm2712' /proc/device-tree/compatible 2>/dev/null; then
            RPI_KERNEL_PREF="/boot/firmware/kernel_2712.img /boot/kernel_2712.img /boot/firmware/kernel8.img /boot/kernel8.img"
        else
            RPI_KERNEL_PREF="/boot/firmware/kernel8.img /boot/kernel8.img /boot/firmware/kernel_2712.img /boot/kernel_2712.img"
        fi
        ;;
    armv7l)
        RPI_KERNEL_PREF="/boot/firmware/kernel7l.img /boot/kernel7l.img /boot/firmware/kernel7.img /boot/kernel7.img"
        ;;
    armv6l)
        RPI_KERNEL_PREF="/boot/firmware/kernel.img /boot/kernel.img"
        ;;
esac
KERNEL=""
for c in "/boot/vmlinuz-$KVER" "/boot/kernel-$KVER" "/boot/bzImage-$KVER" \
         "/boot/firmware/vmlinuz-$KVER" "/boot/firmware/kernel-$KVER" \
         $RPI_KERNEL_PREF; do
    [ -f "$c" ] && { KERNEL=$c; break; }
done
[ -n "$KERNEL" ] || die "kernel image for $KVER not found"
INITRD=""
for c in "/boot/initrd.img-$KVER" "/boot/initrd-$KVER" \
         "/boot/firmware/initrd.img-$KVER" "/boot/initramfs-$KVER" \
         "/boot/firmware/initramfs8" "/boot/firmware/initramfs_2712" \
         "/boot/firmware/initramfs7l" "/boot/firmware/initramfs7" \
         "/boot/firmware/initrd.img" "/boot/initramfs8" \
         "/boot/initramfs_2712" "/boot/initramfs7l" "/boot/initramfs7"; do
    [ -f "$c" ] && { INITRD=$c; break; }
done
[ -n "$INITRD" ] || die "initramfs for $KVER not found (UKI-only systems are not supported)"
log "kernel: $KERNEL"
log "initramfs: $INITRD"

# ---- image ----
free_mb() {
    local mb
    mb=$(df -Pm /var/tmp 2>/dev/null | awk 'NR==2 {print $4}')
    case "$mb" in
        ''|*[!0-9]*) die "could not determine free space in /var/tmp" ;;
    esac
    printf '%s' "$mb"
}

image_uncompressed_size() {
    # Best-effort size of the decompressed image, before decompressing it.
    case "${IMAGE_COMPRESSION:-none}" in
        qcow2)
            qemu-img info "$1" 2>/dev/null | \
                awk -F'[()]' '/virtual size/ {print $2}' | awk '{print $1}'
            ;;
        xz)
            xz --robot --list "$1" 2>/dev/null | \
                awk '$1 == "totals" {print $5}'
            ;;
        gzip|gz)
            gzip -l "$1" 2>/dev/null | awk 'NR==2 {print $2}'
            ;;
        none|raw)
            stat -c '%s' "$1"
            ;;
    esac
}

if [ "$NETBURN" = "0" ]; then
    mkdir -p image
    if [ ! -s image/base.img ]; then
        FREE_MB=$(free_mb)
        DL_BYTES=$(curl -fsSIL --retry 2 --connect-timeout 30 "$IMAGE_URL" 2>/dev/null | \
            awk 'tolower($1) == "content-length:" {gsub("\r", "", $2); print $2}' | \
            tail -1) || true
        case "$DL_BYTES" in
            ''|*[!0-9]*) DL_BYTES=0 ;;
        esac
        if [ "$DL_BYTES" -gt 0 ]; then
            NEED_MB=$((DL_BYTES / 1024 / 1024 + 512))
        else
            NEED_MB=1024
        fi
        if [ "$FREE_MB" -lt "$NEED_MB" ]; then
            die "only ${FREE_MB} MiB free in /var/tmp; downloading needs ~${NEED_MB} MiB. Use --netburn."
        fi
        log "Downloading base image: $IMAGE_URL"
        rm -f image/download
        curl -fL --retry 3 --retry-delay 5 --connect-timeout 30 \
            -o image/download "$IMAGE_URL" || die "download failed"
        if [ -n "${IMAGE_SHA256:-}" ]; then
            echo "$IMAGE_SHA256  image/download" | sha256sum -c - || \
                die "checksum mismatch"
        fi
        RAW_BYTES=$(image_uncompressed_size image/download) || true
        if [ -n "$RAW_BYTES" ] && [ "$RAW_BYTES" -gt 0 ] 2>/dev/null; then
            RAW_MB=$((RAW_BYTES / 1024 / 1024))
            FREE_MB=$(free_mb)
            NEED_MB=$((RAW_MB + 512))
            log "decompressed image: ~${RAW_MB} MiB; /var/tmp free: ${FREE_MB} MiB"
            if [ "$FREE_MB" -lt "$NEED_MB" ]; then
                rm -f image/download
                die "not enough free space to decompress the image (need ~${NEED_MB} MiB); use --netburn"
            fi
        fi
        case "${IMAGE_COMPRESSION:-none}" in
            xz) xz -dc image/download > image/base.img ;;
            gzip|gz) gzip -dc image/download > image/base.img ;;
            zstd|zst) zstd -dc image/download > image/base.img ;;
            qcow2) qemu-img convert -f qcow2 -O raw image/download image/base.img ;;
            none|raw) mv image/download image/base.img ;;
            *) die "unknown image compression: $IMAGE_COMPRESSION" ;;
        esac
        rm -f image/download
    fi
    RAW_SIZE=$(stat -c '%s' image/base.img)
    RAW_MB=$((RAW_SIZE / 1024 / 1024))
    DISK_SIZE=$(blockdev --getsize64 "$TARGET_DISK")
    [ "$RAW_SIZE" -le "$DISK_SIZE" ] || \
        die "image ($RAW_SIZE bytes) is larger than $TARGET_DISK ($DISK_SIZE bytes)"
    # gzip -1 of an OS image is much smaller than the raw image; this keeps a
    # wide margin over the usual ~30% while still failing before the disk is
    # completely full.
    FREE_MB=$(free_mb)
    NEED_MB=$((RAW_MB / 2 + 512))
    log "image: ${RAW_MB} MiB raw; /var/tmp free: ${FREE_MB} MiB"
    if [ "$FREE_MB" -lt "$NEED_MB" ]; then
        die "not enough free space in /var/tmp to compress the image (need ~${NEED_MB} MiB); use --netburn"
    fi
    log "Compressing image for the initramfs (gzip -1)"
    gzip -1 -c image/base.img > image/base.img.gz
    EMBED=image/base.img.gz
else
    log "Netburn mode: the initramfs will stream $NETBURN_URL"
    if [ -n "${IMAGE_RAW_SIZE:-}" ] && [ "${IMAGE_RAW_SIZE:-0}" -gt 0 ]; then
        DISK_SIZE=$(blockdev --getsize64 "$TARGET_DISK")
        [ "$IMAGE_RAW_SIZE" -le "$DISK_SIZE" ] || \
            die "image is larger than $TARGET_DISK"
    fi
fi

# A 1.2 GiB compressed image inside the initramfs needs room in RAM.
if [ "$NETBURN" = "0" ] && [ -n "${MEM_MB:-}" ]; then
    IMG_MB=$(( $(stat -c '%s' "$EMBED") / 1024 / 1024 ))
    if [ "$MEM_MB" -lt $((IMG_MB + 768)) ]; then
        die "only ${MEM_MB} MiB RAM; the embedded initramfs needs ~$((IMG_MB + 768)) MiB. Use --netburn."
    fi
fi

# ---- unpack the running initramfs ----
rm -rf initrd
mkdir -p initrd
log "Unpacking $INITRD"
unmkinitramfs "$INITRD" initrd >/dev/null 2>&1 || die "unmkinitramfs failed"
if [ -d initrd/main ]; then
    MAIN=initrd/main
else
    MAIN=initrd
fi
[ -f "$MAIN/init" ] || die "no /init found in $INITRD (unexpected initramfs layout)"
cp -a "$MAIN/init" "$MAIN/init.iiab-deploy-orig"
rm -f "$MAIN/init"
cp initramfs-init.sh "$MAIN/init"
chmod 755 "$MAIN/init"

# ---- payload ----
rm -rf "$MAIN/payload"
mkdir -p "$MAIN/payload"
tar -xzf payload.tar.gz -C "$MAIN/payload" || die "failed to extract payload"

# ---- embed image ----
if [ "$NETBURN" = "0" ]; then
    cp "$EMBED" "$MAIN/iiab-image.img.gz"
    rm -f image/base.img image/base.img.gz
fi

# ---- make sure target-disk modules are present ----
stage_module() {
    local mod="$1" line f rel dest
    command -v modprobe >/dev/null 2>&1 || return 0
    while IFS= read -r line; do
        case "$line" in
            insmod\ *) f=${line#insmod } ;;
            *) continue ;;
        esac
        [ -f "$f" ] || continue
        case "$f" in
            /lib/modules/"$KVER"/*) rel=${f#/lib/modules/"$KVER"/} ;;
            *) continue ;;
        esac
        dest="$MAIN/lib/modules/$KVER/$rel"
        mkdir -p "$(dirname "$dest")"
        cp -L "$f" "$dest" 2>/dev/null || true
    done < <(modprobe --show-depends "$mod" 2>/dev/null || true)
}

DEP_BACKUP=""
if [ -f "$MAIN/lib/modules/$KVER/modules.dep" ]; then
    DEP_BACKUP="$MAIN/lib/modules/$KVER/modules.dep.iiab-deploy-bak"
    cp -a "$MAIN/lib/modules/$KVER/modules.dep" "$DEP_BACKUP"
fi
for m in nvme nvme-core ahci libahci sd_mod mmc_block sdhci sdhci_pci \
         sdhci_iproc sdhci_of_dwcmshc usb-storage uas xhci_pci xhci_hcd \
         virtio virtio_ring virtio_pci virtio_blk virtio_net dm_mod ext4 vfat; do
    stage_module "$m"
done
if command -v depmod >/dev/null 2>&1; then
    if ! depmod -b "$MAIN" "$KVER" >/dev/null 2>&1; then
        log "WARNING: depmod failed; keeping the original modules.dep"
        if [ -n "$DEP_BACKUP" ]; then
            cp -a "$DEP_BACKUP" "$MAIN/lib/modules/$KVER/modules.dep"
        fi
    fi
fi

# ---- copy kexec + shared libraries ----
copy_bin_with_libs() {
    local bin="$1" root="$2" line lib
    [ -f "$bin" ] || return 0
    mkdir -p "$root$(dirname "$bin")"
    rm -f "$root$bin"
    cp -L "$bin" "$root$bin"
    chmod 755 "$root$bin"
    command -v ldd >/dev/null 2>&1 || return 0
    while IFS= read -r line; do
        case "$line" in
            *'=> not found'*) continue ;;
            *'=>'*) lib=$(printf '%s\n' "$line" | awk '{print $3}') ;;
            /*) lib=$(printf '%s\n' "$line" | awk '{print $1}') ;;
            *) continue ;;
        esac
        [ -n "$lib" ] && [ -f "$lib" ] || continue
        mkdir -p "$root$(dirname "$lib")"
        rm -f "$root$lib"
        cp -L "$lib" "$root$lib" 2>/dev/null || true
    done < <(ldd "$bin" 2>/dev/null || true)
}
if command -v kexec >/dev/null 2>&1; then
    copy_bin_with_libs "$(command -v kexec)" "$MAIN"
fi
if command -v gzip >/dev/null 2>&1; then
    copy_bin_with_libs "$(command -v gzip)" "$MAIN"
fi
for b in wipefs blockdev blkid; do
    if command -v "$b" >/dev/null 2>&1; then
        copy_bin_with_libs "$(command -v "$b")" "$MAIN"
    fi
done
if [ "$NETBURN" = "1" ]; then
    for b in wget ip; do
        if command -v "$b" >/dev/null 2>&1; then
            copy_bin_with_libs "$(command -v "$b")" "$MAIN"
        fi
    done
fi

# ---- busybox applets for netburn ----
if [ -x "$MAIN/bin/busybox" ]; then
    for app in ip udhcpc wget gunzip gzip zcat insmod modprobe; do
        if [ ! -e "$MAIN/bin/$app" ] && [ ! -e "$MAIN/usr/bin/$app" ] && \
           [ ! -e "$MAIN/sbin/$app" ] && [ ! -e "$MAIN/usr/sbin/$app" ]; then
            ln -sf busybox "$MAIN/bin/$app" 2>/dev/null || true
        fi
    done
fi

# ---- repack ----
log "Repacking initramfs"
( cd "$MAIN" && find . -print0 | cpio --null -ov --format=newc 2>/dev/null ) \
    | gzip -1 > initramfs.cpio.gz || die "repack failed"
[ -s initramfs.cpio.gz ] || die "repacked initramfs is empty"
log "initramfs size: $(du -h initramfs.cpio.gz | awk '{print $1}')"

# ---- kexec ----
CMDLINE="root=/dev/ram rw quiet panic=10 console=tty0 console=ttyS0,115200 iiab_deploy=1 iiab_deploy_disk=$TARGET_DISK iiab_deploy_profile=$PROFILE iiab_deploy_netburn=$NETBURN iiab_deploy_reboot=$FINAL_REBOOT"
# Pi 5 (BCM2712) exposes the debug UART as ttyAMA10; ttyS0 is Bluetooth.
if grep -qa 'bcm2712' /proc/device-tree/compatible 2>/dev/null; then
    CMDLINE=${CMDLINE/console=ttyS0,115200/console=ttyAMA10,115200}
fi
if [ "$NETBURN" = "1" ]; then
    CMDLINE="$CMDLINE iiab_deploy_url=$NETBURN_URL"
fi
log "Loading kexec kernel"
kexec -l "$KERNEL" --initrd=initramfs.cpio.gz --command-line="$CMDLINE" \
    || die "kexec -l failed; the running system was not touched"
sync
echo "IIAB_DEPLOY_KEXEC_READY"
log "Executing kexec"
kexec -e || die "kexec -e failed"
'''

INITRAMFS_INIT_SH = r'''#!/bin/sh
# IIAB deploy initramfs init: write the new image and inject first-boot data.
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

LOG() { echo "[iiab-deploy-init] $*"; }
FATAL() {
    LOG "FATAL: $*"
    sync
    sleep 30
    reboot -f
    exit 1
}

mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sysfs /sys 2>/dev/null || true
mount -t devtmpfs devtmpfs /dev 2>/dev/null || true

for app in ip udhcpc wget gunzip gzip zcat insmod modprobe; do
    if ! command -v "$app" >/dev/null 2>&1 && [ -x /bin/busybox ]; then
        ln -sf /bin/busybox "/bin/$app" 2>/dev/null || true
    fi
done

DISK=""
NETBURN="0"
URL=""
PROFILE=""
REBOOT_AFTER="0"
for arg in $(cat /proc/cmdline 2>/dev/null); do
    case "$arg" in
        iiab_deploy_disk=*) DISK=${arg#*=} ;;
        iiab_deploy_netburn=*) NETBURN=${arg#*=} ;;
        iiab_deploy_url=*) URL=${arg#*=} ;;
        iiab_deploy_profile=*) PROFILE=${arg#*=} ;;
        iiab_deploy_reboot=*) REBOOT_AFTER=${arg#*=} ;;
    esac
done
[ -n "$DISK" ] || FATAL "iiab_deploy_disk missing"

CONF=/payload/var/lib/iiab-deploy/config.env
if [ -f "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi
HOSTNAME=${HOSTNAME:-box}
LOG_DIR=${LOG_DIR:-/var/log/iiab-deploy}
STATE_DIR=${STATE_DIR:-/var/lib/iiab-deploy}

# Wait for the target disk and load storage drivers.
i=0
while [ "$i" -lt 30 ]; do
    [ -b "$DISK" ] && break
    for m in nvme nvme-core ahci libahci sd_mod mmc_block sdhci sdhci_pci \
             usb-storage uas xhci_pci xhci_hcd virtio virtio_ring virtio_pci \
             virtio_blk dm_mod; do
        modprobe "$m" 2>/dev/null || true
    done
    for m in nvme-core nvme libahci ahci sd_mod mmc_block sdhci sdhci_pci \
             virtio virtio_ring virtio_pci virtio_blk dm_mod; do
        for f in /lib/modules/*/kernel/*/"$m".ko* /lib/modules/*/kernel/*/*/"$m".ko*; do
            [ -f "$f" ] && insmod "$f" 2>/dev/null || true
        done
    done
    sleep 1
    i=$((i + 1))
done
[ -b "$DISK" ] || FATAL "target disk $DISK not found"
LOG "target disk: $DISK"

# Remove stale signatures only when we are ready to write.  This is not a
# secure erase.  Delaying it until after the netburn network is up avoids
# making the old system unbootable if DHCP fails first.
wipe_target() {
    command -v wipefs >/dev/null 2>&1 && wipefs -a "$DISK" 2>/dev/null || true
}

if [ "$NETBURN" = "1" ]; then
    [ -n "$URL" ] || FATAL "iiab_deploy_url missing"
    cat > /udhcpc.script <<'EOS'
#!/bin/sh
case "$1" in
    bound|renew)
        ip addr flush dev "$interface" 2>/dev/null || true
        ip addr add "$ip/${subnet:-255.255.255.0}" dev "$interface" 2>/dev/null || true
        [ -n "${router:-}" ] && ip route add default via "$router" dev "$interface" 2>/dev/null || true
        [ -n "${dns:-}" ] && echo "nameserver ${dns%% *}" > /etc/resolv.conf 2>/dev/null || true
        ;;
esac
EOS
    chmod +x /udhcpc.script
    LOG "bringing up the network for netburn"
    for n in /sys/class/net/*; do
        n=$(basename "$n")
        [ "$n" = "lo" ] && continue
        ip link set "$n" up 2>/dev/null || true
        udhcpc -i "$n" -q -n -t 8 -T 3 -s /udhcpc.script >/dev/null 2>&1 || true
    done
    i=0
    while [ "$i" -lt 30 ]; do
        ip addr show 2>/dev/null | awk '/inet / {print $2}' | \
            grep -qvE '^(127\.|169\.254\.)' && break
        sleep 1
        i=$((i + 1))
    done
    if ! ip addr show 2>/dev/null | awk '/inet / {print $2}' | \
        grep -qvE '^(127\.|169\.254\.)'; then
        FATAL "netburn needs a routable IPv4 address, but none was configured"
    fi
    ip addr show 2>/dev/null || true
    wipe_target
    LOG "streaming image from $URL"
    mkdir -p /tmp
    rm -f /tmp/wget.ok /tmp/gunzip.ok
    ( wget -T 30 -O - "$URL"; [ $? -eq 0 ] && : > /tmp/wget.ok ) | \
        ( gzip -dc; [ $? -eq 0 ] && : > /tmp/gunzip.ok ) | \
        dd of="$DISK" bs=1048576
    DD_RC=$?
    if [ "$DD_RC" -ne 0 ] || [ ! -f /tmp/wget.ok ] || [ ! -f /tmp/gunzip.ok ]; then
        FATAL "netburn image write failed (dd=$DD_RC; incomplete download or gzip stream)"
    fi
else
    wipe_target
    LOG "writing embedded image"
    mkdir -p /tmp
    rm -f /tmp/gunzip.ok
    ( gzip -dc /iiab-image.img.gz; [ $? -eq 0 ] && : > /tmp/gunzip.ok ) | \
        dd of="$DISK" bs=1048576
    DD_RC=$?
    if [ "$DD_RC" -ne 0 ] || [ ! -f /tmp/gunzip.ok ]; then
        FATAL "embedded image write failed (dd=$DD_RC; incomplete gzip stream)"
    fi
fi
sync
sleep 1

DEVNAME=$(basename "$DISK")
case "$DISK" in
    *[0-9]) PART_GLOB="${DISK}p*" ;;
    *) PART_GLOB="${DISK}[0-9]*" ;;
esac
for p in $PART_GLOB; do
    [ -b "$p" ] && rm -f "$p" 2>/dev/null || true
done
blockdev --rereadpt "$DISK" 2>/dev/null || true
i=0
while [ "$i" -lt 20 ]; do
    set -- $PART_GLOB
    [ -b "$1" ] && break
    blockdev --rereadpt "$DISK" 2>/dev/null || true
    sleep 1
    i=$((i + 1))
done
if ! ls $PART_GLOB >/dev/null 2>&1; then
    for part in /sys/block/"$DEVNAME"/"$DEVNAME"*; do
        [ -e "$part/dev" ] || continue
        name=$(basename "$part")
        dev=$(cat "$part/dev" 2>/dev/null) || continue
        major=${dev%:*}
        minor=${dev#*:}
        [ -b "/dev/$name" ] || mknod "/dev/$name" b "$major" "$minor" 2>/dev/null || true
    done
fi

mkdir -p /newroot
ROOT_PART=""
for p in $PART_GLOB; do
    [ -b "$p" ] || continue
    fs=$(blkid -o value -s TYPE "$p" 2>/dev/null || true)
    case "$fs" in
        ext4|ext3|ext2|xfs|btrfs) ;;
        *) continue ;;
    esac
    if mount -t "$fs" -o ro "$p" /newroot 2>/dev/null; then
        if [ -e /newroot/etc/os-release ] || [ -e /newroot/sbin/init ] || \
           [ -e /newroot/usr/lib/systemd/systemd ]; then
            ROOT_PART=$p
            break
        fi
        umount /newroot 2>/dev/null || true
    fi
done
[ -n "$ROOT_PART" ] || FATAL "could not find the new root filesystem"
mount -o remount,rw /newroot 2>/dev/null || true
LOG "new root: $ROOT_PART"

mkdir -p /newroot/boot/firmware /newroot/boot/efi
BOOT_MOUNT=""
for p in $PART_GLOB; do
    [ "$p" = "$ROOT_PART" ] && continue
    [ -b "$p" ] || continue
    fs=$(blkid -o value -s TYPE "$p" 2>/dev/null || true)
    [ "$fs" = "vfat" ] || continue
    # Probe for a Raspberry Pi boot partition first.  Some RPi images also
    # carry an EFI/ directory, so checking the RPi markers first avoids
    # misclassifying them as an x86 ESP.
    if mount -t vfat -o rw "$p" /newroot/boot/firmware 2>/dev/null; then
        if [ -e /newroot/boot/firmware/cmdline.txt ] || \
           [ -e /newroot/boot/firmware/start4.elf ] || \
           [ -e /newroot/boot/firmware/start.elf ]; then
            BOOT_MOUNT=/newroot/boot/firmware
            break
        fi
        umount /newroot/boot/firmware 2>/dev/null || true
    fi
    # Older Raspbian images keep the firmware files directly in /boot.
    if mount -t vfat -o rw "$p" /newroot/boot 2>/dev/null; then
        if [ -e /newroot/boot/cmdline.txt ] || \
           [ -e /newroot/boot/start4.elf ] || \
           [ -e /newroot/boot/start.elf ]; then
            BOOT_MOUNT=/newroot/boot
            break
        fi
        umount /newroot/boot 2>/dev/null || true
    fi
    if mount -t vfat -o rw "$p" /newroot/boot/efi 2>/dev/null; then
        if [ -e /newroot/boot/efi/EFI ]; then
            BOOT_MOUNT=/newroot/boot/efi
            break
        fi
        umount /newroot/boot/efi 2>/dev/null || true
    fi
done
[ -n "$BOOT_MOUNT" ] && LOG "boot partition: $BOOT_MOUNT" || \
    LOG "WARNING: boot partition not mounted"

cp -a /payload/. /newroot/ || FATAL "copying payload failed"
chmod 755 /newroot/usr/local/sbin/iiab-deploy-firstboot 2>/dev/null || true
chmod 600 /newroot/var/lib/iiab-deploy/config.env 2>/dev/null || true

SEED=/newroot/var/lib/cloud/seed/nocloud
mkdir -p "$SEED"
for f in user-data meta-data network-config; do
    if [ -f "/payload/var/lib/iiab-deploy/cloudinit/$f" ]; then
        cp "/payload/var/lib/iiab-deploy/cloudinit/$f" "$SEED/$f"
    fi
done
if [ -n "$BOOT_MOUNT" ]; then
    for f in user-data meta-data network-config; do
        [ -f "/payload/var/lib/iiab-deploy/cloudinit/$f" ] && \
            cp "/payload/var/lib/iiab-deploy/cloudinit/$f" "$BOOT_MOUNT/$f" 2>/dev/null || true
    done
fi
if [ -f /newroot/boot/cmdline.txt ]; then
    for f in user-data meta-data network-config; do
        [ -f "/payload/var/lib/iiab-deploy/cloudinit/$f" ] && \
            cp "/payload/var/lib/iiab-deploy/cloudinit/$f" "/newroot/boot/$f" 2>/dev/null || true
    done
fi

echo "$HOSTNAME" > /newroot/etc/hostname
if [ -f /newroot/etc/hosts ]; then
    sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$HOSTNAME/" /newroot/etc/hosts 2>/dev/null || true
    grep -q '^127\.0\.1\.1' /newroot/etc/hosts 2>/dev/null || \
        echo "127.0.1.1 $HOSTNAME" >> /newroot/etc/hosts
fi
# systemd treats an empty machine-id as NOT first boot.  Its
# "uninitialized" marker keeps ConditionFirstBoot=yes units (SSH host key
# generation, root filesystem resize, ...) enabled.
printf 'uninitialized\n' > /newroot/etc/machine-id 2>/dev/null || true
rm -f /newroot/var/lib/dbus/machine-id 2>/dev/null || true

for svc in /lib/systemd/system/ssh.service /usr/lib/systemd/system/ssh.service; do
    if [ -e "/newroot$svc" ]; then
        mkdir -p /newroot/etc/systemd/system/multi-user.target.wants
        ln -sf "$svc" /newroot/etc/systemd/system/multi-user.target.wants/ssh.service
        break
    fi
done
touch /newroot/boot/ssh 2>/dev/null || true
[ -n "$BOOT_MOUNT" ] && touch "$BOOT_MOUNT/ssh" 2>/dev/null || true

CMD=""
if [ -f /newroot/boot/firmware/cmdline.txt ]; then
    CMD=/newroot/boot/firmware/cmdline.txt
elif [ -f /newroot/boot/cmdline.txt ]; then
    CMD=/newroot/boot/cmdline.txt
fi
if [ -n "$CMD" ]; then
    # The kernel uses the last console= token for /dev/console.  Remove any
    # tty0/tty1 console, ensure the serial console is present, then append
    # tty1 last.  systemd's status must stay on tty1, not follow the installer
    # to its log VT (tty3).
    sed -i -E 's/console=tty[01]([[:space:]]|$)//g' "$CMD" 2>/dev/null || true
    sed -i -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' "$CMD" 2>/dev/null || true
    # Keep the image's serial console when it has one (ttyAMA10 on Pi 5);
    # ttyS0 is Bluetooth on that board, not a console.
    grep -qE 'console=(ttyS|ttyAMA|serial)' "$CMD" || \
        printf ' console=ttyS0,115200' >> "$CMD"
    printf ' console=tty1' >> "$CMD"
fi
if [ -f /newroot/etc/default/grub ]; then
    grep -qE 'console=(ttyS|ttyAMA|serial)' /newroot/etc/default/grub || \
        sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT="\(.*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 console=ttyS0,115200"/' \
        /newroot/etc/default/grub 2>/dev/null || true
    grep -q 'console=tty1' /newroot/etc/default/grub || \
        sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT="\(.*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 console=tty1"/' \
        /newroot/etc/default/grub 2>/dev/null || true
fi
for f in /newroot/boot/grub/grub.cfg /newroot/boot/efi/EFI/*/grub.cfg; do
    [ -f "$f" ] || continue
    grep -q 'console=tty1' "$f" && continue
    sed -i -E '/^[[:space:]]*linux(e?fi)?[[:space:]]/ s/$/ console=tty1/' "$f" 2>/dev/null || true
done

sync

if [ "$REBOOT_AFTER" = "1" ] || [ "$PROFILE" = "rpi" ]; then
    LOG "rebooting into the new system"
    reboot -f
    exit 0
fi

# x86: boot the new kernel directly if possible.
K=$(ls -1t /newroot/boot/vmlinuz-* 2>/dev/null | head -1)
if [ -n "$K" ]; then
    NEWVER=${K##*/vmlinuz-}
    I="/newroot/boot/initrd.img-$NEWVER"
    [ -f "$I" ] || I=$(ls -1t /newroot/boot/initrd.img-* 2>/dev/null | head -1)
else
    I=""
fi
UUID=$(blkid -s UUID -o value "$ROOT_PART" 2>/dev/null || true)
if [ -n "$K" ] && [ -n "$I" ] && [ -n "$UUID" ] && \
   command -v kexec >/dev/null 2>&1; then
    LOG "kexec into new kernel $K"
    if kexec -l "$K" --initrd="$I" \
        --command-line="root=UUID=$UUID ro quiet console=ttyS0,115200 console=tty1" \
        2>/dev/null; then
        umount "$BOOT_MOUNT" 2>/dev/null || true
        umount /newroot 2>/dev/null || true
        sync
        kexec -e && exit 0
        LOG "new-kernel kexec failed; rebooting"
    fi
fi
LOG "rebooting into the new system"
reboot -f
'''

# ---------------------------------------------------------------------------
# Staging, upload, and post-boot follow-up
# ---------------------------------------------------------------------------


def shell_env(values: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in values.items():
        if value is None:
            value = ""
        lines.append(f"{key}={shlex.quote(str(value))}")
    return "\n".join(lines) + "\n"


def pin_values(
    probe: dict[str, Any], pin_ip: bool
) -> tuple[str, str, str, str]:
    if not pin_ip:
        return "", "", "", ""
    ip4 = parse_ip_map(str(probe.get("IP4", "")))
    iface = primary_interface(probe)
    cidr = ip4.get(iface) or (next(iter(ip4.values())) if ip4 else "")
    if not cidr or cidr.startswith("169.254."):
        return "", "", "", ""
    addr = cidr.split("/", 1)[0]
    netmask = prefix_to_netmask(cidr)
    gateway = str(probe.get("GATEWAY4", "")).strip()
    dns = str(probe.get("DNS4", "")).split()
    return addr, netmask, gateway, (dns[0] if dns else "")


def make_tar_gz(
    root: Path, out: Any, *, exclude: tuple[str, ...] = ()
) -> None:
    close = False
    if isinstance(out, (str, Path)):
        fh = open(out, "wb")
        close = True
    else:
        fh = out
    try:
        with tarfile.open(fileobj=fh, mode="w:gz") as tar:
            for path in sorted(root.rglob("*")):
                relative = path.relative_to(root)
                if exclude and relative.parts and relative.parts[0] in exclude:
                    continue
                arc = relative.as_posix()
                info = tar.gettarinfo(str(path), arcname=arc)
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                if info.isfile():
                    with open(path, "rb") as src:
                        tar.addfile(info, src)
                else:
                    tar.addfile(info)
    finally:
        if close:
            fh.close()


def mask_rpi_userconfig(payload: Path, profile: str) -> None:
    """Mask Raspberry Pi OS's first-boot user dialog in the injected payload.

    cloud-init creates the deploy user and then masks the unit, but the boot
    transaction has already queued its start, so systemd logs a spurious
    "Failed to start userconfig.service".  Masking it before the boot avoids
    that message.
    """
    if profile != "rpi":
        return
    (payload / "etc/systemd/system/userconfig.service").symlink_to("/dev/null")


def make_stage(
    *,
    args: argparse.Namespace,
    probe: dict[str, Any],
    pr: PRSet,
    image: ImageInfo,
    hostname: str,
    post_user: str,
    disk_dev: str,
    is_root_disk: bool,
    roles: list[str],
    roles_override: bool,
    admin_console_refs: list[str],
    user_data: str,
    network_config: str,
    meta_data: str,
    profile: str,
    netburn_url: str,
    netburn_image_size: int,
) -> Path:
    if args.keep_payload:
        stage = Path(args.keep_payload).expanduser().resolve()
        if stage.exists() and (not stage.is_dir() or any(stage.iterdir())):
            die(f"--keep-payload directory is not empty: {stage}")
        stage.mkdir(parents=True, exist_ok=True)
    else:
        stage = Path(tempfile.mkdtemp(prefix="iiab-deploy."))

    payload = stage / "payload"
    (payload / "etc/systemd/system/cloud-init.target.wants").mkdir(parents=True)
    (payload / "usr/local/sbin").mkdir(parents=True)
    (payload / "var/lib/iiab-deploy/cloudinit").mkdir(parents=True)

    # Raspberry Pi OS asks for a username/password on tty8 via
    # userconfig.service.  cloud-init creates the deploy user earlier and then
    # masks the unit, but by then systemd has already queued its start, so the
    # journal shows a spurious "Failed to start userconfig.service".  Mask it
    # before the first boot instead.
    mask_rpi_userconfig(payload, profile)

    pin_ip, pin_netmask, pin_gateway, pin_dns = pin_values(
        probe, not args.no_pin_ip
    )
    current_hostname = str(probe.get("HOSTNAME", ""))
    arch = str(probe.get("ARCH", ""))
    final_reboot = "1" if (profile == "rpi" or arch not in ("x86_64", "amd64")) else "0"
    roles_text = " ".join(roles)
    roles_auto_text = " ".join(pr.auto_roles)
    env_values: dict[str, Any] = {
        "PR_REPO": pr.repo,
        "PR_NUMBER": pr.number,
        "PR_NUMBERS": json.dumps(pr.numbers),
        "PR_TITLE": pr.title,
        "PR_URL": pr.url,
        "PR_URLS": json.dumps(pr.urls),
        "PR_REF": pr.merge_ref or pr.head_ref,
        "PR_REFS": " ".join(pr.refs),
        "PR_REF_HEAD": pr.head_ref,
        "PR_REF_HEADS": " ".join(pr.ref_heads),
        "PR_HEAD_SHA": pr.head_sha,
        "PR_HEAD_SHAS": " ".join(pr.head_shas),
        "PR_MERGE_REF": pr.merge_ref,
        "PROFILE": profile,
        "ARCH": arch,
        "OLD_HOSTNAME": current_hostname,
        "HOSTNAME": hostname,
        "TARGET_DISK": disk_dev,
        "ROOT_DISK": str(probe.get("ROOT_DISK", "")),
        "IS_ROOT_DISK": "1" if is_root_disk else "0",
        "IMAGE_URL": image.url,
        "IMAGE_SHA256": image.sha256,
        "IMAGE_COMPRESSION": image.compression,
        "IMAGE_LABEL": image.label,
        "IMAGE_RAW_SIZE": netburn_image_size,
        "NETBURN": "1" if netburn_url else "0",
        "NETBURN_URL": netburn_url,
        "ROLES": roles_text,
        "ROLES_AUTO": roles_auto_text,
        "ROLES_OVERRIDE": "1" if roles_override else "0",
        "ADMIN_CONSOLE": "0" if args.no_admin_console else "1",
        "ADMIN_CONSOLE_REF": admin_console_refs[0] if admin_console_refs else "",
        "ADMIN_CONSOLE_REFS": " ".join(admin_console_refs),
        "RUN_MODULE_TESTS": (
            "1" if pr.modules_changed and not args.no_module_tests else "0"
        ),
        "IIAB_INSTALL_ARGS": args.install_args,
        "RPI_UPGRADE": "0" if args.skip_rpi_upgrade else "1",
        "PIN_IP": pin_ip,
        "PIN_NETMASK": pin_netmask,
        "PIN_GATEWAY": pin_gateway,
        "PIN_DNS": pin_dns,
        "FINAL_REBOOT": final_reboot,
        "INSTALL_REBOOT": args.reboot,
        "MEM_MB": str(probe.get("MEM_MB", "")),
        "FREE_MB": str(probe.get("FREE_MB", "")),
        "POST_USER": post_user,
    }
    env_text = shell_env(env_values)
    (stage / "config.env").write_text(env_text, encoding="utf-8")
    (payload / "var/lib/iiab-deploy/config.env").write_text(
        env_text, encoding="utf-8"
    )
    os.chmod(payload / "var/lib/iiab-deploy/config.env", 0o600)

    (payload / "etc/systemd/system/iiab-deploy-firstboot.service").write_text(
        FIRSTBOOT_UNIT, encoding="utf-8"
    )
    # Keep the console on the boot/install log instead of a login prompt until
    # the installer starts.  The installer uses tty3 for its log and tty4 for a
    # pager; tty1 is reserved for systemd's status.  Instance drop-ins stop
    # getty on those screens, while tty2 and tty5..6 (Ctrl+Alt+F2) still work;
    # the serial template covers whichever UART the kernel is using.
    for unit in FIRSTBOOT_GETTY_DROPIN_UNITS:
        dropin = (
            payload
            / "etc/systemd/system"
            / f"{unit}.d"
            / "iiab-deploy-firstboot.conf"
        )
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text(FIRSTBOOT_GETTY_DROPIN, encoding="utf-8")
    (payload / "var/lib/iiab-deploy/pending").write_text("", encoding="utf-8")
    firstboot = payload / "usr/local/sbin/iiab-deploy-firstboot"
    firstboot.write_text(FIRSTBOOT_SH, encoding="utf-8")
    os.chmod(firstboot, 0o755)
    link = (
        payload
        / "etc/systemd/system/cloud-init.target.wants/"
        "iiab-deploy-firstboot.service"
    )
    link.symlink_to("../iiab-deploy-firstboot.service")

    cloud = payload / "var/lib/iiab-deploy/cloudinit"
    (cloud / "user-data").write_text(user_data, encoding="utf-8")
    (cloud / "network-config").write_text(network_config, encoding="utf-8")
    (cloud / "meta-data").write_text(meta_data, encoding="utf-8")
    os.chmod(cloud / "user-data", 0o600)

    deploy_id = uuid.uuid4().hex
    (payload / "var/lib/iiab-deploy/deploy-id").write_text(
        deploy_id + "\n", encoding="utf-8"
    )
    (stage / "deploy-id").write_text(deploy_id + "\n", encoding="utf-8")

    (payload / "var/lib/iiab-deploy/pr.json").write_text(
        json.dumps(pr.as_dict(), indent=2), encoding="utf-8"
    )

    (stage / "remote-setup.sh").write_text(REMOTE_SETUP_SH, encoding="utf-8")
    (stage / "initramfs-init.sh").write_text(
        INITRAMFS_INIT_SH, encoding="utf-8"
    )
    os.chmod(stage / "remote-setup.sh", 0o755)
    os.chmod(stage / "initramfs-init.sh", 0o755)
    make_tar_gz(payload, stage / "payload.tar.gz")
    return stage


def upload_stage(remote: Remote, stage: Path) -> None:
    log(f"uploading stage to {remote.target}:{REMOTE_STAGE}")
    ssh_run(
        remote,
        f"rm -rf {shlex.quote(REMOTE_STAGE)}; mkdir -p {shlex.quote(REMOTE_STAGE)}",
        sudo=True,
        check=True,
        timeout=120,
    )
    buf = io.BytesIO()
    # payload.tar.gz is what the remote setup extracts; do not ship the
    # uncompressed copy of the same tree as well.
    make_tar_gz(stage, buf, exclude=("payload",))
    tar_cmd = f"tar -xzf - -C {shlex.quote(REMOTE_STAGE)}"
    if not remote.is_root:
        tar_cmd = "sudo -n " + tar_cmd
    p = subprocess.run(
        ssh_base(remote) + [tar_cmd],
        input=buf.getvalue(),
        capture_output=True,
    )
    if p.returncode != 0:
        die(
            "failed to upload stage: " + (p.stderr or b"").decode("utf-8", "replace")
        )
    ssh_run(
        remote,
        f"chmod +x {shlex.quote(REMOTE_STAGE)}/*.sh",
        sudo=True,
        check=True,
        timeout=60,
    )
    log("stage uploaded")


def run_remote_setup(remote: Remote) -> bool:
    script = f"bash {shlex.quote(REMOTE_STAGE + '/remote-setup.sh')}"
    remote_cmd = script if remote.is_root else "sudo -n " + script
    cmd = ssh_base(remote) + [remote_cmd]
    log("preparing the initramfs on the target (this can take a while)")
    p = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert p.stdout is not None
    seen_ready = False
    lines: list[str] = []
    after_ready: list[str] = []
    for line in p.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
        if "IIAB_DEPLOY_KEXEC_READY" in line:
            seen_ready = True
        elif seen_ready:
            after_ready.append(line)
    rc = p.wait()
    if not seen_ready:
        if any("FATAL" in line for line in lines):
            die(
                "remote setup failed; the target was not modified.  See the "
                "FATAL message above."
            )
        if rc not in (0, 255):
            die(f"remote setup failed (exit {rc}); the target was not modified")
        # The kexec syscall can kill the SSH connection before its last
        # output reaches us.  The deploy-id check in wait_for_ssh will tell
        # us whether the handoff actually happened.
        warn(
            "did not see the kexec handoff marker, but the connection closed "
            "cleanly; assuming the target is rebooting"
        )
    if any("FATAL" in line or "kexec -e failed" in line for line in after_ready):
        die("kexec -e failed on the target; it is still running the old system")
    return True


def detect_local_ip(target: str) -> str:
    ip = target
    try:
        ip = socket.gethostbyname(target)
    except OSError:
        pass
    if shutil.which("ip"):
        p = run(["ip", "route", "get", ip], check=False)
        m = re.search(r"\bsrc\s+(\S+)", p.stdout or "")
        if m:
            return m.group(1)
    if shutil.which("hostname"):
        p = run(["hostname", "-I"], check=False)
        if (p.stdout or "").split():
            return p.stdout.split()[0]
    return "127.0.0.1"


class ImageServer:
    """A tiny read-only HTTP server for the netburn image."""

    def __init__(self, image_path: Path, bind: str, port: int):
        self.image_path = image_path
        self.size = image_path.stat().st_size
        self.filename = image_path.name
        self._lock = threading.Lock()
        self.bytes_sent = 0
        self.completed = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path not in ("/", "/" + outer.filename, "/image.img.gz"):
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(outer.size))
                self.end_headers()
                sent = 0
                try:
                    with open(outer.image_path, "rb") as fh:
                        while True:
                            chunk = fh.read(1024 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                            with outer._lock:
                                outer.bytes_sent += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                if sent == outer.size:
                    with outer._lock:
                        outer.completed += 1

            def log_message(self, fmt: str, *args: Any) -> None:
                log("http: " + (fmt % args))

        self.server: ThreadingHTTPServer
        if ":" in bind:
            class V6Server(ThreadingHTTPServer):
                address_family = socket.AF_INET6

            self.server = V6Server((bind, port), Handler)
        else:
            self.server = ThreadingHTTPServer((bind, port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )

    def start(self) -> int:
        self.thread.start()
        return int(self.server.server_address[1])

    def wait_for_transfer(self, stall_minutes: int = NETBURN_STALL_MINUTES) -> bool:
        """Block until the image has been served once.

        The image is streamed by the target's initramfs, which runs *before*
        the new system boots.  Stopping the server while bytes are still
        flowing would leave the target with a half-written disk, so wait for
        the transfer (or for a long stall) before the SSH wait begins.
        """
        total_mb = self.size / (1024 * 1024)
        last_bytes = -1
        last_change = time.time()
        last_log = last_change
        while True:
            with self._lock:
                done = self.completed > 0
                sent = self.bytes_sent
            if done:
                log(f"netburn: image served ({total_mb:.0f} MiB)")
                return True
            now = time.time()
            if sent != last_bytes:
                last_bytes = sent
                last_change = now
                if now - last_log >= 10:
                    last_log = now
                    log(
                        f"netburn: served {min(sent / (1024 * 1024), total_mb):.0f}/{total_mb:.0f} MiB"
                    )
            elif now - last_change > stall_minutes * 60:
                warn(
                    f"netburn: no transfer progress for {stall_minutes} minutes"
                )
                return False
            time.sleep(2)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def verify_sha256(path: Path, expected: str) -> None:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    actual = h.hexdigest()
    if actual.lower() != expected.lower():
        die(
            f"checksum mismatch for {path.name}: expected {expected}, got {actual}"
        )


def prepare_netburn_image(
    image: ImageInfo, cache_dir: Path
) -> tuple[Path, Path]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw = cache_dir / (image.label + ".raw")
    gz = cache_dir / (image.label + ".raw.gz")
    stamp = cache_dir / (image.label + ".raw.sha256")
    trusted = (
        raw.is_file()
        and raw.stat().st_size > 0
        and stamp.is_file()
        and stamp.read_text(encoding="utf-8").strip().lower()
        == image.sha256.lower()
    )
    if not trusted:
        if raw.exists():
            raw.unlink()
        download = cache_dir / (image.label + ".download")
        if download.exists():
            download.unlink()
        log(f"downloading {image.url}")
        run(
            [
                "curl",
                "-fL",
                "--retry",
                "3",
                "--retry-delay",
                "5",
                "--connect-timeout",
                "30",
                "--progress-bar",
                "-o",
                str(download),
                image.url,
            ],
            capture=False,
        )
        verify_sha256(download, image.sha256)
        log("preparing the raw image")
        try:
            if image.compression == "qcow2":
                if not shutil.which("qemu-img"):
                    die(
                        "qemu-img is required to convert the Ubuntu cloud "
                        "image (install qemu-utils)"
                    )
                subprocess.run(
                    [
                        "qemu-img",
                        "convert",
                        "-f",
                        "qcow2",
                        "-O",
                        "raw",
                        str(download),
                        str(raw),
                    ],
                    check=True,
                )
            else:
                with open(raw, "wb") as out:
                    if image.compression == "xz":
                        if not shutil.which("xz"):
                            die(
                                "xz is required to decompress the "
                                "Raspberry Pi image"
                            )
                        subprocess.run(
                            ["xz", "-dc", str(download)], stdout=out, check=True
                        )
                    elif image.compression in ("gzip", "gz"):
                        subprocess.run(
                            ["gzip", "-dc", str(download)], stdout=out, check=True
                        )
                    elif image.compression in ("zstd", "zst"):
                        if not shutil.which("zstd"):
                            die("zstd is required to decompress the image")
                        subprocess.run(
                            ["zstd", "-dc", str(download)], stdout=out, check=True
                        )
                    else:
                        out.close()
                        shutil.move(str(download), str(raw))
        except Exception:
            raw.unlink(missing_ok=True)
            raise
        if download.exists():
            download.unlink()
        stamp.write_text(image.sha256 + "\n", encoding="utf-8")
    else:
        log(f"using cached {raw}")
    if not gz.is_file() or gz.stat().st_mtime < raw.stat().st_mtime:
        if not shutil.which("gzip"):
            die("gzip is required to prepare the netburn image")
        log("compressing image for the netburn server (gzip -1)")
        tmp_gz = gz.with_name(gz.name + ".tmp")
        try:
            with open(tmp_gz, "wb") as out:
                subprocess.run(
                    ["gzip", "-1", "-c", str(raw)], stdout=out, check=True
                )
            tmp_gz.replace(gz)
        except Exception:
            tmp_gz.unlink(missing_ok=True)
            raise
    return raw, gz


def wait_for_ssh(
    candidates: list[Remote], timeout_minutes: int, deploy_id: str
) -> Remote | None:
    deadline = time.time() + timeout_minutes * 60
    check = (
        f"test \"$(cat {shlex.quote(STATE_DIR + '/deploy-id')} 2>/dev/null)\" "
        f"= {shlex.quote(deploy_id)} && echo IIAB_DEPLOY_SSH_OK"
    )
    log(
        "waiting for SSH on the new system: "
        + ", ".join(c.target for c in candidates)
    )
    while time.time() < deadline:
        for cand in candidates:
            p = ssh_run(
                cand,
                check,
                check=False,
                timeout=15,
                insecure=True,
            )
            if p.returncode == 0 and "IIAB_DEPLOY_SSH_OK" in (p.stdout or ""):
                log(f"connected to {cand.target}")
                return cand
        time.sleep(5)
    return None


def follow_firstboot(
    candidates: list[Remote],
    *,
    timeout_minutes: int,
    show: bool,
    deploy_id: str,
) -> tuple[dict[str, Any] | None, Remote | None]:
    log_path = f"{LOG_DIR}/firstboot.log"
    result_path = f"{STATE_DIR}/result.json"
    deadline = time.time() + timeout_minutes * 60
    offset = 0
    done = False
    active: Remote | None = candidates[0] if candidates else None

    # The unit has been observed enabled in cloud-init.target.wants but never
    # queued by systemd on the first boot (no journal entry, no "attempted"
    # marker).  Ask for it explicitly; this is a no-op when it is already
    # running or has already finished (the state markers make the conditions
    # fail), and --no-block keeps the SSH call from waiting for a oneshot.
    start_script = f"""
DEV={shlex.quote(STATE_DIR + '/deploy-id')}
[ "$(cat "$DEV" 2>/dev/null)" = {shlex.quote(deploy_id)} ] || exit 3
systemctl start --no-block iiab-deploy-firstboot.service
exit 0
"""
    for cand in candidates:
        p = ssh_run(cand, start_script, check=False, timeout=30, insecure=True)
        if p.returncode != 0:
            p = ssh_run(
                cand,
                start_script,
                sudo=True,
                check=False,
                timeout=30,
                insecure=True,
            )
        if p.returncode == 0:
            active = cand
            break

    while active is not None and time.time() < deadline:
        marker = f"IIAB_DEPLOY_MARKER_{os.getpid()}_{int(time.time() * 1000)}"
        script = f"""
DEV={shlex.quote(STATE_DIR + '/deploy-id')}
[ "$(cat "$DEV" 2>/dev/null)" = {shlex.quote(deploy_id)} ] || exit 3
LOG={shlex.quote(log_path)}
if [ -f "$LOG" ]; then tail -c +{offset + 1} "$LOG"; fi
echo
echo {marker}_SIZE
stat -c %s "$LOG" 2>/dev/null || echo 0
echo {marker}_STATUS
[ -f {STATE_DIR}/done ] && echo done
[ -f {STATE_DIR}/failed ] && echo failed
exit 0
"""
        p = ssh_run(
            active, script, check=False, timeout=45, insecure=True
        )
        if p.returncode != 0:
            p = ssh_run(
                active,
                script,
                sudo=True,
                check=False,
                timeout=45,
                insecure=True,
            )
        if p.returncode != 0:
            for cand in candidates:
                if cand.target == active.target:
                    continue
                p = ssh_run(
                    cand, script, check=False, timeout=20, insecure=True
                )
                if p.returncode != 0:
                    p = ssh_run(
                        cand,
                        script,
                        sudo=True,
                        check=False,
                        timeout=20,
                        insecure=True,
                    )
                if p.returncode == 0:
                    log(f"following the install on {cand.target}")
                    active = cand
                    break
        if p.returncode == 0:
            out = p.stdout or ""
            size_marker = marker + "_SIZE"
            status_marker = marker + "_STATUS"
            if size_marker in out and status_marker in out:
                chunk, rest = out.split(size_marker, 1)
                size_text, status_text = rest.split(status_marker, 1)
                if show and chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                size_lines = size_text.strip().splitlines()
                try:
                    size = int(size_lines[0]) if size_lines else 0
                except ValueError:
                    size = 0
                if size < offset:
                    offset = 0
                else:
                    offset = size
                status = status_text.strip()
                if "done" in status or "failed" in status:
                    done = True
                    break
        time.sleep(5)

    if not done:
        warn(
            "timed out waiting for the first-boot result; the install may still "
            "be running on tty0"
        )

    raw = ""
    for cand in candidates:
        for use_sudo in (False, True):
            p = ssh_run(
                cand,
                (
                    f"test \"$(cat {shlex.quote(STATE_DIR + '/deploy-id')} "
                    f"2>/dev/null)\" = {shlex.quote(deploy_id)} && "
                    f"cat {shlex.quote(result_path)} 2>/dev/null"
                ),
                sudo=use_sudo,
                check=False,
                timeout=30,
                insecure=True,
            )
            if p.returncode == 0 and (p.stdout or "").strip().startswith("{"):
                raw = (p.stdout or "").strip()
                active = cand
                break
        if raw:
            break
    if not raw:
        return None, active
    try:
        return json.loads(raw), active
    except json.JSONDecodeError:
        warn("could not parse the remote result.json")
        return None, active


def print_result(result: dict[str, Any] | None, remote: Remote) -> None:
    print()
    print("=" * 70)
    if result:
        print(f"IIAB deploy finished: {result.get('status', 'unknown')}")
        print(f"  PR:           {result.get('pr_url', '')}")
        print(f"  Profile:      {result.get('profile', '')}")
        print(f"  Hostname:     {result.get('hostname', '')}")
        print(f"  Roles:        {' '.join(result.get('roles') or []) or '<none>'}")
        print(f"  iiab-install: {result.get('install_rc')}")
        print(f"  admin console: {result.get('admin_console_rc')}")
        admin_console_refs = result.get("admin_console_refs") or []
        print(
            "  admin console ref: "
            f"{', '.join(admin_console_refs) if admin_console_refs else 'default branch'}"
        )
        print(f"  roles:        {result.get('roles_rc')}")
        print(f"  modules:      {result.get('module_tests_rc')}")
        reboot = result.get("reboot")
        if reboot:
            reason = result.get("reboot_reason") or ""
            print(f"  reboot:       {reboot}" + (f" ({reason})" if reason else ""))
        print(f"  Log:          {result.get('log', '')}")
        if result.get("state_file"):
            print(f"  State file:   {result['state_file']}")
    else:
        print("No result.json was found; the install may still be running.")
    print("=" * 70)
    print(f"Follow live:  ssh {remote.target} 'sudo tail -n +1 -F {LOG_DIR}/firstboot.log'")
    print(f"Attach:       ssh -t {remote.target} 'sudo tmux attach -t iiab-deploy'")
    print(f"              (or: ssh -t {remote.target} 'sudo screen -r iiab-deploy')")
    print(f"Journal:      ssh {remote.target} 'sudo journalctl -u iiab-deploy-firstboot -b --no-pager'")
    print(f"Old host key: ssh-keygen -R {remote.host}")
    print()


def format_bytes(value: Any) -> str:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return str(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def print_plan(
    *,
    remote: Remote,
    probe: dict[str, Any],
    pr: PRSet,
    image: ImageInfo,
    hostname: str,
    disk_dev: str,
    disk_info: dict[str, Any],
    is_root_disk: bool,
    profile: str,
    roles: list[str],
    roles_override: bool,
    admin_console: bool,
    admin_console_refs: list[str],
    network_notes: list[str],
    netburn_url: str,
    post_user: str,
) -> None:
    print()
    print("=" * 70)
    print("IIAB reimage plan")
    print("=" * 70)
    print(f"Target:        {remote.target}")
    print(f"Current host:  {probe.get('HOSTNAME', '?')} ({probe.get('OS_PRETTY', '?')})")
    print(f"New hostname:  {hostname}")
    print(f"Profile:       {profile}  ({probe.get('MODEL') or probe.get('ARCH', '?')})")
    print(f"Architecture:  {probe.get('ARCH', '?')}")
    print(f"Target disk:   {disk_dev}  {format_bytes(disk_info.get('SIZE', 0))}  "
          f"{disk_info.get('MODEL', '')}  "
          f"{'(contains the running root)' if is_root_disk else ''}")
    print(f"Image:         {image.label}")
    print(f"               {image.url}")
    print(f"Checksum:      {image.sha256}")
    print(f"Target RAM:    {probe.get('MEM_MB', '?')} MiB; "
          f"/var/tmp free: {probe.get('FREE_MB', '?')} MiB")
    print(f"PR:            {pr.url}  [{pr.state}{', draft' if pr.draft else ''}]")
    if len(pr.items) > 1:
        print(f"PRs:           {', '.join(pr.urls)}")
    print(f"PR ref:        {', '.join(pr.refs)}")
    print(f"Changed roles: {' '.join(pr.auto_roles) or '<none>'}")
    print(f"Roles to run:  {' '.join(roles) or '<none>'}"
          f"{' (override)' if roles_override else ' (auto)'}"
          f"  [0-init runs first via runroles-base.yml]")
    admin_label = "enabled" if admin_console else "disabled"
    if admin_console_refs:
        admin_label += f" ({', '.join(admin_console_refs)})"
    print(f"Admin Console: {admin_label}")
    print(f"Post-boot SSH: {post_user}@{remote.host}")
    print("Console:       tty0 and ttyS0,115200")
    if not is_root_disk:
        print(
            "WARNING:      the selected disk is not the disk that holds the "
            "running root.\n"
            "              After the write, the firmware may still boot the "
            "old disk; fix the boot order/entry."
        )
    if netburn_url:
        print(f"Netburn:       {netburn_url}")
    for note in network_notes:
        print(f"Network:       {note}")
    print("=" * 70)
    print("This will overwrite the target disk.  There is no undo.")
    print("=" * 70)


def print_local_plan(
    *,
    device: str,
    disk_info: dict[str, Any],
    image: ImageInfo,
    pr: PRSet,
    hostname: str,
    profile: str,
    roles: list[str],
    roles_override: bool,
    admin_console: bool,
    admin_console_refs: list[str],
    post_user: str,
) -> None:
    print()
    print("=" * 70)
    print("IIAB local image plan")
    print("=" * 70)
    print(
        f"Target device:  {device}  {format_bytes(disk_info.get('SIZE', 0))}  "
        f"{disk_info.get('MODEL', '')}"
    )
    print(f"Image:          {image.url}")
    print(f"Compression:    {image.compression}")
    print(f"Checksum:       {image.sha256 or '<none supplied>'}")
    print(f"New hostname:   {hostname}")
    print(f"Profile:        {profile}")
    print(f"PR:             {pr.url}  [{pr.state}{', draft' if pr.draft else ''}]")
    if len(pr.items) > 1:
        print(f"PRs:            {', '.join(pr.urls)}")
    print(f"PR ref:         {', '.join(pr.refs)}")
    print(f"Roles to run:   {' '.join(roles) or '<none>'}"
          f"{' (override)' if roles_override else ' (auto)'}")
    admin_label = "enabled" if admin_console else "disabled"
    if admin_console_refs:
        admin_label += f" ({', '.join(admin_console_refs)})"
    print(f"Admin Console:  {admin_label}")
    print(f"First-boot user: {post_user}")
    print("First boot:     IIAB installation runs locally after the Pi boots")
    print("=" * 70)
    print("This will overwrite the target device.  There is no undo.")
    print("=" * 70)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

__version__ = "0.1.0"


def valid_hostname(name: str) -> bool:
    if not name or len(name) > 253:
        return False
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    return bool(re.fullmatch(rf"{label}(?:\.{label})*", name))


def run_local_mode(args: argparse.Namespace) -> int:
    if args.netburn:
        die("--netburn cannot be combined with --local-device")
    if args.ip or args.gateway or args.dns:
        die("--ip, --gateway, and --dns require an SSH target")
    if not args.image:
        die("--image is required with --local-device")
    device, disk_info = validate_local_device(args.local_device)
    remote_image = is_remote_image(args.image)
    if remote_image:
        image_path: Path | None = None
        image = remote_image_info(args.image, args.disable_verify)
    else:
        image_path, image = local_image_info(args.image)
    profile = "rpi" if args.profile == "auto" else args.profile
    arch = "aarch64" if profile == "rpi" else "x86_64"

    pr = resolve_pr_set(args.pr)
    check_pr_merges(pr, enabled=not args.skip_merge_check)
    if args.no_admin_console and args.admin_console_pr:
        die("--admin-console-pr cannot be combined with --no-admin-console")
    admin_console_pr = resolve_admin_console_pr_set(args.admin_console_pr)
    check_pr_merges(admin_console_pr, enabled=not args.skip_merge_check)
    admin_console_refs = admin_console_pr.refs

    probe: dict[str, Any] = {
        "HOSTNAME": "",
        "OS_PRETTY": "local image",
        "MODEL": "local media",
        "ARCH": arch,
        "ROOT_DISK": device,
        "MEM_MB": "",
        "FREE_MB": "",
        "IP4": "",
        "IP6": "",
        "GATEWAY4": "",
        "GATEWAY6": "",
        "DNS4": "",
    }
    hostname = (args.hostname or "box").strip()
    if not valid_hostname(hostname):
        die(f"invalid hostname: {hostname!r}")
    user_data_path = Path(args.cloudinit_userdata).expanduser()
    network_path = Path(args.cloudinit_networkconfig).expanduser()
    if not user_data_path.is_file():
        die(f"missing {user_data_path}")
    if not network_path.is_file():
        die(f"missing {network_path}")
    user_data = rewrite_user_data(
        user_data_path.read_text(encoding="utf-8"), hostname
    )
    network_config = normalize_local_network_config(
        network_path.read_text(encoding="utf-8")
    )
    post_user = args.post_user or parse_post_user(user_data, profile)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", post_user):
        die(f"invalid post-boot user name: {post_user!r}")
    meta_data = (
        f"instance-id: iiab-deploy-{hostname}-{int(time.time())}\n"
        f"local-hostname: {hostname}\n"
    )

    if args.roles is not None:
        raw_roles = [r for r in re.split(r"[\s,]+", args.roles) if r]
        roles_override = True
    else:
        raw_roles = list(pr.auto_roles)
        roles_override = False
    roles: list[str] = []
    seen: set[str] = set()
    for role in raw_roles:
        if not re.match(r"^[A-Za-z0-9_.-]+$", role) or ".." in role:
            die(f"invalid role name: {role!r}")
        if role not in seen:
            seen.add(role)
            roles.append(role)

    print_local_plan(
        device=device,
        disk_info=disk_info,
        image=image,
        pr=pr,
        hostname=hostname,
        profile=profile,
        roles=roles,
        roles_override=roles_override,
        admin_console=not args.no_admin_console,
        admin_console_refs=admin_console_refs,
        post_user=post_user,
    )
    if not args.yes and not args.dry_run:
        if not sys.stdin.isatty():
            die("refusing to overwrite without --yes (stdin is not a TTY)")
        answer = input(f"Type the target device path ({device}) to confirm: ")
        if answer.strip() != device:
            die("confirmation did not match; aborted")

    stage: Path | None = None
    try:
        stage = make_stage(
            args=args,
            probe=probe,
            pr=pr,
            image=image,
            hostname=hostname,
            post_user=post_user,
            disk_dev=device,
            is_root_disk=False,
            roles=roles,
            roles_override=roles_override,
            admin_console_refs=admin_console_refs,
            user_data=user_data,
            network_config=network_config,
            meta_data=meta_data,
            profile=profile,
            netburn_url="",
            netburn_image_size=0,
        )
        log(f"stage: {stage}")
        if args.dry_run:
            log("dry run: no changes made to the local device")
            return 0
        if remote_image:
            image_path = fetch_remote_image(
                image,
                Path(args.cache_dir).expanduser() / "images",
                args.disable_verify,
            )
        else:
            assert image_path is not None
            verify_image_source(
                image_path, image.sha256, args.disable_verify
            )
        write_local_image(
            image_path,
            device,
            image.compression,
        )
        install_local_payload(stage, device)
        log(f"local image ready on {device}")
        print(
            "Boot the device when ready.  The IIAB first-boot installer will "
            "run on the new system and write its log to "
            f"{LOG_DIR}/firstboot.log."
        )
        return 0
    finally:
        if stage is not None and not args.keep_payload:
            shutil.rmtree(stage, ignore_errors=True)


def check_kexec_safety(probe: dict[str, Any]) -> None:
    secure = str(probe.get("SECUREBOOT", "")).lower()
    if "enabled" in secure:
        die(
            "Secure Boot is enabled on the target.  kexec of the prepared "
            "kernel/initramfs would be blocked.  Disable Secure Boot first."
        )
    lockdown = str(probe.get("LOCKDOWN", ""))
    if "[integrity]" in lockdown or "[confidentiality]" in lockdown:
        die(
            f"kernel lockdown is active ({lockdown}); kexec is restricted.  "
            "Disable lockdown/Secure Boot first."
        )
    if str(probe.get("KEXEC_DISABLED", "0")).strip() == "1":
        die("kernel.kexec_load_disabled=1 on the target; kexec is disabled.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    epilog = textwrap.dedent(
        """\
        Examples:
          %(prog)s 192.168.1.219 4543
          %(prog)s xk@box 4543 --yes --hostname box --disk /dev/nvme0n1
          %(prog)s 192.168.1.219 https://github.com/iiab/iiab/pull/4543 \\
              --roles 0-init,7-edu-apps,network,zimantic --netburn
          %(prog)s --local-device /dev/disk/by-path/... \\
              --image ~/Downloads/raspios.img.xz 4543 --yes
          %(prog)s --local-device /dev/disk/by-path/... \\
              --image https://example.com/release/raspios.img.zst 4543

        The target is reimaged with Raspberry Pi OS Lite arm64 when it is a
        Raspberry Pi, otherwise with the Ubuntu 26.04 cloud image.  Both use
        IIAB's tiny profile.  The PR's changed roles are detected from its
        changed files; --roles overrides that list.

        --netburn (aliases: --pxe, --ipxe) serves the image from this host over
        plain HTTP and is the safest option for small disks, low-RAM systems,
        and Raspberry Pis.
        """
    )
    p = argparse.ArgumentParser(
        description=(
            "Reimage an SSH-accessible machine or local removable media and "
            "install IIAB from a PR."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    p.add_argument(
        "address",
        nargs="?",
        help="[user@]host[:port] of the target (omit for --local-device)",
    )
    p.add_argument(
        "pr",
        nargs="?",
        help=(
            "PR number(s), comma-separated (4543,4544), or full "
            "github.com/.../pull/4543 URL(s)"
        ),
    )
    p.add_argument(
        "--local-device",
        help="write a local image to this whole USB/microSD block device",
    )
    p.add_argument(
        "--image",
        help=(
            "raw image for --local-device: a local .img/.xz/.gz/.zst file "
            "or an http(s) URL"
        ),
    )
    p.add_argument(
        "--disable-verify",
        action="store_true",
        help="skip local/remote image checksum verification and checksum lookup",
    )
    p.add_argument(
        "--yes", action="store_true", help="do not ask for hostname confirmation"
    )
    p.add_argument(
        "--hostname", help="hostname for the new system (default: current)"
    )
    p.add_argument(
        "--expect-hostname",
        help="abort unless the target's current hostname matches this",
    )
    p.add_argument(
        "--disk",
        help="whole target disk (default: the only whole disk)",
    )
    p.add_argument(
        "--profile",
        choices=("auto", "rpi", "ubuntu"),
        default="auto",
        help="image profile (default: auto-detect Raspberry Pi)",
    )
    p.add_argument(
        "--roles",
        help="comma/space-separated roles to run after install (default: auto-detect from the PR)",
    )
    p.add_argument(
        "--cloudinit-userdata",
        default=DEFAULT_CLOUDINIT_USERDATA,
        help=f"user-data file (default: {DEFAULT_CLOUDINIT_USERDATA})",
    )
    p.add_argument(
        "--cloudinit-networkconfig",
        default=DEFAULT_CLOUDINIT_NETWORKCONFIG,
        help=f"network-config file (default: {DEFAULT_CLOUDINIT_NETWORKCONFIG})",
    )
    p.add_argument(
        "--post-user",
        help="user created by cloud-init for post-boot SSH (default: from user-data)",
    )
    p.add_argument("--identity", "-i", help="SSH private key")
    p.add_argument("--port", type=int, help="SSH port (or use host:port)")
    p.add_argument(
        "--netburn",
        "--pxe",
        "--ipxe",
        action="store_true",
        dest="netburn",
        help="serve the image over HTTP from this host instead of embedding it",
    )
    p.add_argument(
        "--http-address",
        default="0.0.0.0",
        help="address for the netburn HTTP server to bind (default: 0.0.0.0)",
    )
    p.add_argument(
        "--http-port",
        type=int,
        default=0,
        help="port for the netburn HTTP server (default: choose a free port)",
    )
    p.add_argument(
        "--cache-dir",
        default=CACHE_DIR,
        help=(
            "netburn and remote image cache "
            f"(default: {CACHE_DIR}; remote images go in its images/ subdir)"
        ),
    )
    p.add_argument(
        "--install-args",
        default="--risky",
        help="arguments for iiab-install (default: --risky; use '' for strict)",
    )
    p.add_argument(
        "--skip-rpi-upgrade",
        action="store_true",
        help="skip apt full-upgrade on the new Raspberry Pi OS",
    )
    p.add_argument(
        "--reboot",
        choices=("auto", "always", "never"),
        default="auto",
        help=(
            "reboot after a successful install.  auto reboots only when the "
            "system asks for it (/run/reboot-required) or when the install "
            "changed Wi-Fi firmware links; always keeps the old behaviour; "
            "never leaves the installed services running (default: auto)"
        ),
    )
    p.add_argument(
        "--ip",
        metavar="CIDR",
        help="override the pinned IPv4 address, e.g. 192.168.1.50/24",
    )
    p.add_argument(
        "--gateway",
        help="override the pinned IPv4 default gateway",
    )
    p.add_argument(
        "--dns",
        help="override the pinned DNS servers (comma/space separated)",
    )
    p.add_argument(
        "--no-pin-ip",
        action="store_true",
        help="leave the new system on DHCP instead of pinning the current IPv4",
    )
    p.add_argument(
        "--no-pin-ipv6",
        action="store_true",
        help="do not pin the current global IPv6 address",
    )
    p.add_argument(
        "--no-module-tests",
        action="store_true",
        help="do not run modules/tests/get_curl.yml when modules/ changed",
    )
    p.add_argument(
        "--skip-merge-check",
        action="store_true",
        help="do not test whether the requested PRs merge cleanly before deploying",
    )
    p.add_argument(
        "--no-admin-console",
        action="store_true",
        help="do not install or enable IIAB's Admin Console (enabled by default)",
    )
    p.add_argument(
        "--admin-console-pr",
        metavar="PR",
        help=(
            "install Admin Console PR(s) during first boot, comma-separated "
            "(e.g. 677,678); accepts a number, owner/repo#number, or "
            "GitHub PR URL"
        ),
    )
    p.add_argument(
        "--no-follow",
        action="store_true",
        help="wait for the result without tailing the first-boot log",
    )
    p.add_argument(
        "--boot-timeout",
        type=int,
        default=30,
        help="minutes to wait for SSH on the new system (default: 30)",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=360,
        help="minutes to wait for the first-boot result (default: 360)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="probe, resolve, and validate everything, but do not touch the target",
    )
    p.add_argument(
        "--keep-payload",
        metavar="DIR",
        help="write the generated stage to DIR and keep it",
    )
    p.add_argument("--debug", action="store_true", help="show tracebacks")
    p.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    args = p.parse_args(argv)
    if args.local_device:
        if args.address and args.pr:
            p.error("--local-device accepts one PR positional and no target address")
        if args.pr is None and args.address:
            args.pr, args.address = args.address, None
        if args.pr is None:
            p.error("one or more PR numbers or URLs are required")
        if not args.image:
            p.error("--image is required with --local-device")
    elif not args.address or not args.pr:
        p.error("address and PR are required unless --local-device is used")
    return args


def main(argv: list[str] | None = None) -> int:
    args: argparse.Namespace | None = None
    stage: Path | None = None
    server: ImageServer | None = None
    raw_argv = sys.argv[1:] if argv is None else argv
    if raw_argv[:1] == [LOCAL_PAYLOAD_HELPER]:
        if len(raw_argv) != 3:
            die(f"{LOCAL_PAYLOAD_HELPER} requires a stage path and device")
        if os.geteuid() != 0:
            die(f"{LOCAL_PAYLOAD_HELPER} must run as root")
        install_local_payload(Path(raw_argv[1]), raw_argv[2])
        return 0
    args = parse_args(argv)
    try:
        if args.local_device:
            return run_local_mode(args)
        remote = parse_address(args.address)
        if args.identity:
            remote.identity = args.identity
        if args.port:
            remote.port = args.port

        log(f"probing {remote.target}")
        probe = probe_remote(remote)
        check_kexec_safety(probe)
        if args.no_pin_ip and (args.ip or args.gateway or args.dns):
            warn("--no-pin-ip is set; ignoring --ip/--gateway/--dns")
        elif args.ip or args.gateway or args.dns:
            probe = apply_network_overrides(
                probe,
                ip=args.ip,
                gateway=args.gateway,
                dns=args.dns,
            )

        arch = str(probe.get("ARCH", ""))
        os_id = str(probe.get("OS_ID", "")).lower()
        if os_id and os_id not in (
            "ubuntu",
            "debian",
            "raspbian",
            "linuxmint",
            "pop",
            "neon",
        ):
            die(
                f"unsupported target OS: {probe.get('OS_PRETTY') or os_id}.  "
                "This tool expects an apt-based Debian/Ubuntu derivative."
            )
        profile = args.profile
        if profile == "auto":
            profile = "rpi" if is_raspberry_pi(probe) else "ubuntu"
        if profile == "rpi":
            if arch == "armv7l":
                capability = rpi_arm64_capability(probe)
                if capability is True:
                    warn(
                        "the target is running a 32-bit armv7l kernel, but "
                        "its hardware identifies as arm64-capable; continuing"
                    )
                elif capability is False:
                    die(
                        "the target reports armv7l and its hardware is not "
                        "arm64-capable"
                    )
                else:
                    die(
                        "the target reports armv7l; cannot verify that its "
                        "hardware is arm64-capable"
                    )
            if arch not in ("aarch64", "arm64", "armv6l", "armv7l"):
                die(f"Raspberry Pi profile does not support architecture {arch}")
        else:
            if arch not in ("x86_64", "amd64", "aarch64", "arm64"):
                die(f"Ubuntu 26.04 cloud images do not support architecture {arch}")

        disk_dev, disk_info, is_root_disk = choose_disk(probe, args.disk)

        pr = resolve_pr_set(args.pr)
        for item in pr.items:
            log(
                f"PR: {item.title} [{item.state}{', draft' if item.draft else ''}]"
            )
        check_pr_merges(pr, enabled=not args.skip_merge_check)
        log(f"changed roles: {' '.join(pr.auto_roles) or '<none>'}")
        if pr.modules_changed:
            log("PR also changes modules/; get_curl tests will run on first boot")
        if args.no_admin_console and args.admin_console_pr:
            die("--admin-console-pr cannot be combined with --no-admin-console")
        admin_console_pr = resolve_admin_console_pr_set(args.admin_console_pr)
        check_pr_merges(admin_console_pr, enabled=not args.skip_merge_check)
        admin_console_refs = admin_console_pr.refs

        log("resolving the image")
        image = choose_image(profile, arch)
        log(f"image: {image.label}")

        current_hostname = str(probe.get("HOSTNAME", "")).strip()
        if args.expect_hostname and current_hostname != args.expect_hostname:
            die(
                f"target hostname is {current_hostname!r}, expected "
                f"{args.expect_hostname!r}; refusing to overwrite it"
            )
        hostname = (args.hostname or current_hostname or "box").strip()
        if not valid_hostname(hostname):
            die(f"invalid hostname: {hostname!r}")

        user_data_path = Path(args.cloudinit_userdata).expanduser()
        network_path = Path(args.cloudinit_networkconfig).expanduser()
        if not user_data_path.is_file():
            die(f"missing {user_data_path}")
        if not network_path.is_file():
            die(f"missing {network_path}")
        user_data = user_data_path.read_text(encoding="utf-8")
        network_config = network_path.read_text(encoding="utf-8")
        post_user = args.post_user or parse_post_user(user_data, profile)
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", post_user):
            die(f"invalid post-boot user name: {post_user!r}")

        user_data = rewrite_user_data(user_data, hostname)
        network_config, network_notes = rewrite_network_config(
            network_config,
            probe,
            pin_ip=not args.no_pin_ip,
            pin_ipv6=not args.no_pin_ipv6,
        )
        meta_data = (
            f"instance-id: iiab-deploy-{hostname}-{int(time.time())}\n"
            f"local-hostname: {hostname}\n"
        )

        if args.roles is not None:
            raw_roles = [r for r in re.split(r"[\s,]+", args.roles) if r]
            roles_override = True
        else:
            raw_roles = list(pr.auto_roles)
            roles_override = False
        roles: list[str] = []
        seen: set[str] = set()
        for role in raw_roles:
            if not re.match(r"^[A-Za-z0-9_.-]+$", role) or ".." in role:
                die(f"invalid role name: {role!r}")
            if role not in seen:
                seen.add(role)
                roles.append(role)

        pin_ip, _, _, _ = pin_values(probe, not args.no_pin_ip)

        netburn_url = ""
        netburn_image_size = 0

        print_plan(
            remote=remote,
            probe=probe,
            pr=pr,
            image=image,
            hostname=hostname,
            disk_dev=disk_dev,
            disk_info=disk_info,
            is_root_disk=is_root_disk,
            profile=profile,
            roles=roles,
            roles_override=roles_override,
            admin_console=not args.no_admin_console,
            admin_console_refs=admin_console_refs,
            network_notes=network_notes,
            netburn_url=(
                "(not downloaded in --dry-run; would be served over HTTP)"
                if args.netburn and args.dry_run
                else "(will be served over HTTP after confirmation)"
                if args.netburn
                else ""
            ),
            post_user=post_user,
        )

        if not args.yes and not args.dry_run:
            if not sys.stdin.isatty():
                die("refusing to overwrite without --yes (stdin is not a TTY)")
            answer = input(
                f"Type the current hostname ({current_hostname}) to confirm: "
            )
            if answer.strip() != current_hostname:
                die("confirmation did not match; aborted")

        if args.dry_run:
            log("dry run: building the payload locally for validation")
            stage = make_stage(
                args=args,
                probe=probe,
                pr=pr,
                image=image,
                hostname=hostname,
                post_user=post_user,
                disk_dev=disk_dev,
                is_root_disk=is_root_disk,
                roles=roles,
                roles_override=roles_override,
                admin_console_refs=admin_console_refs,
                user_data=user_data,
                network_config=network_config,
                meta_data=meta_data,
                profile=profile,
                netburn_url="",
                netburn_image_size=0,
            )
            log(f"stage: {stage}")
            if args.keep_payload:
                log("kept the stage")
            else:
                shutil.rmtree(stage, ignore_errors=True)
                stage = None
            log("dry run: no changes made to the target")
            return 0

        if args.netburn:
            raw, gz = prepare_netburn_image(
                image, Path(args.cache_dir).expanduser()
            )
            netburn_image_size = raw.stat().st_size
            bind = args.http_address
            host = bind
            if bind in ("0.0.0.0", "::", ""):
                host = detect_local_ip(remote.host)
            server = ImageServer(gz, bind, args.http_port)
            port = server.start()
            url_host = f"[{host}]" if ":" in host else host
            netburn_url = f"http://{url_host}:{port}/{gz.name}"
            log(f"netburn server: {netburn_url}")

        stage = make_stage(
            args=args,
            probe=probe,
            pr=pr,
            image=image,
            hostname=hostname,
            post_user=post_user,
            disk_dev=disk_dev,
            is_root_disk=is_root_disk,
            roles=roles,
            roles_override=roles_override,
            admin_console_refs=admin_console_refs,
            user_data=user_data,
            network_config=network_config,
            meta_data=meta_data,
            profile=profile,
            netburn_url=netburn_url,
            netburn_image_size=netburn_image_size,
        )
        log(f"stage: {stage}")
        deploy_id = (stage / "deploy-id").read_text(encoding="utf-8").strip()
        if not deploy_id:
            die("internal error: empty deploy id")

        upload_stage(remote, stage)
        run_remote_setup(remote)
        log("the target is now writing the new image; SSH will drop")
        if args.netburn and server is not None:
            log("waiting for the netburn image transfer to finish")
            if not server.wait_for_transfer():
                warn(
                    "the target did not finish downloading the image; it may "
                    "have lost the network or already rebooted"
                )

        hosts: list[str] = []
        for candidate in (
            pin_ip,
            remote.host,
            f"{hostname}.local",
            hostname,
            "10.10.10.10",
        ):
            if candidate and candidate not in hosts:
                hosts.append(candidate)
        # The reimaged system uses the image's default SSH port, so also try
        # 22 when the old system was reached on a custom port.
        old_port = remote.port or DEFAULT_SSH_PORT
        ports = [old_port]
        if old_port != DEFAULT_SSH_PORT:
            ports.append(DEFAULT_SSH_PORT)
        candidates = [
            Remote(
                host=h,
                user=post_user,
                port=p,
                identity=remote.identity,
            )
            for h in hosts
            for p in ports
        ]

        live = wait_for_ssh(candidates, args.boot_timeout, deploy_id)
        if not live:
            warn(
                "SSH did not come back.  The machine may be on tty0, on a "
                "different DHCP address, or still writing the image."
            )
            print(
                "Check the physical/serial console (tty0), or try:\n"
                f"  ssh {post_user}@{hostname}.local\n"
                f"  ssh {post_user}@{hostname}\n"
                "The install may still be running in iiab-deploy-firstboot.service."
            )
            return 2

        result, active = follow_firstboot(
            candidates,
            timeout_minutes=args.timeout,
            show=not args.no_follow,
            deploy_id=deploy_id,
        )
        print_result(result, active or live)
        if not result:
            return 2
        if result.get("status") != "success":
            return 1
        return 0
    except SystemExit:
        raise
    except KeyboardInterrupt:
        die("interrupted")
    except DeployError as e:
        die(str(e))
    except Exception as e:
        if getattr(args, "debug", False):
            raise
        die(f"unexpected error: {e}")
    finally:
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass
        if stage is not None and not getattr(args, "keep_payload", None):
            shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
