#!/usr/bin/env python3
"""
iiab-flash - write an IIAB image to a local USB or microSD device.

This is the local-media half of the IIAB deploy tools.  It writes a raw
Raspberry Pi OS (or other prepared) image to a block device, mounts the new
filesystems, injects the cloud-init NoCloud seed and the IIAB first-boot
service, and leaves the device ready to boot.  It does not use SSH or kexec.

The image can be a local .img/.xz/.gz/.zst file or an http(s) URL.  The
shared first-boot payload lives in the firstboot/ directory next to this
file.  Use iiab_deploy.py to reimage a machine over SSH instead.

Examples:
  ./iiab/iiab_flash.py --local-device /dev/disk/by-path/... \
      --image ~/Downloads/2026-10-06-raspios-trixie-arm64-lite.img.xz 4543
  ./iiab/iiab_flash.py --local-device /dev/sdm \
      --image https://example.com/release/raspios-trixie.img.zst 4543 --yes
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

FIRSTBOOT_DIR = Path(__file__).resolve().parent / "firstboot"
FIRSTBOOT_GETTY_DROPIN_UNITS = (
    "getty@tty1.service",
    "getty@tty3.service",
    "getty@tty4.service",
    "serial-getty@ttyS0.service",
    "serial-getty@ttyAMA0.service",
)


def _read_payload(name: str) -> str:
    path = FIRSTBOOT_DIR / name
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise SystemExit(f"iiab deploy payload missing: {path}") from None


FIRSTBOOT_GETTY_DROPIN = _read_payload("getty-dropin.conf")
FIRSTBOOT_UNIT = _read_payload("iiab-deploy-firstboot.service")
FIRSTBOOT_SH = _read_payload("firstboot.sh")

__version__ = "0.1.0"

DEFAULT_REPO = "iiab/iiab"

DEFAULT_ADMIN_CONSOLE_REPO = "iiab/iiab-admin-console"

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
            check=False,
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
                if (
                    isinstance(user, dict)
                    and user.get("name")
                    and str(user["name"]) != "default"
                ):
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


def _parse_network_config(
    text: str, *, require_wrapped_version: bool
) -> tuple[Any, dict[str, Any]]:
    yaml = _load_yaml()
    if yaml is None:
        return None, {}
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
        if require_wrapped_version and "version" not in data:
            die("network-config: the network: mapping has no version")
    return yaml, data


def _require_network_config_v2(data: dict[str, Any]) -> None:
    version = data.get("version")
    if version is not None and version != 2:
        die(
            "network-config must be version 2 "
            f"(found version {version!r}); convert it before deploying"
        )


def _dump_network_config(yaml: Any, data: dict[str, Any]) -> str:
    data["version"] = 2
    return yaml.safe_dump(
        data,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    )


def normalize_local_network_config(text: str) -> str:
    """Normalize a local NoCloud config without renaming its interfaces."""
    yaml, data = _parse_network_config(
        text, require_wrapped_version=False
    )
    if yaml is None:
        return text
    _require_network_config_v2(data)
    return _dump_network_config(yaml, data)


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


def _unmount_device(device: str) -> None:
    for _, mountpoint in _device_mounts(device):
        run(
            ["umount", mountpoint],
            check=False,
            timeout=30,
            die_on_timeout=False,
        )


def _refresh_partitions(device: str) -> None:
    run(
        _local_privileged_command(["blockdev", "--rereadpt", device]),
        check=False,
        timeout=30,
        die_on_timeout=False,
    )
    if shutil.which("udevadm"):
        run(["udevadm", "settle"], check=False, timeout=30, die_on_timeout=False)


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


def _decompressor_command(compression: str) -> str:
    command = {
        "xz": "xz",
        "gzip": "gzip",
        "zstd": "zstd",
    }.get(compression, "")
    if not command or not shutil.which(command):
        die(f"{command or compression} is required to decompress the image")
    return command


def _curl_download(url: str, dest: Path) -> None:
    log(f"downloading {url}")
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
            str(dest),
            url,
        ],
        capture=False,
    )


def _local_raw_size(image_path: Path, compression: str) -> int:
    if compression == "none":
        return image_path.stat().st_size
    command = _decompressor_command(compression)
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
    try:
        _curl_download(image.url, download)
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
            command = _decompressor_command(compression)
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
    _refresh_partitions(device)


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

    _unmount_device(device)
    _refresh_partitions(device)
    _unmount_device(device)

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
# Stage building
# ---------------------------------------------------------------------------


def shell_env(values: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in values.items():
        if value is None:
            value = ""
        lines.append(f"{key}={shlex.quote(str(value))}")
    return "\n".join(lines) + "\n"


def make_tar_gz(
    root: Path, out: Any, *, exclude: tuple[str, ...] = ()
) -> None:
    """Write root as a gzip tar with root-owned entries."""

    def as_root(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = 0
        info.gid = 0
        info.uname = "root"
        info.gname = "root"
        return info

    close = False
    if isinstance(out, (str, Path)):
        fh = open(out, "wb")
        close = True
    else:
        fh = out
    try:
        with tarfile.open(fileobj=fh, mode="w:gz") as tar:
            for path in sorted(root.iterdir()):
                if path.name not in exclude:
                    tar.add(path, arcname=path.name, filter=as_root)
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

    pin_ip = pin_netmask = pin_gateway = pin_dns = ""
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

    make_tar_gz(payload, stage / "payload.tar.gz")
    return stage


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


def device_confirm_token(device: str, disk_info: dict[str, Any]) -> str:
    """Return the short "<name> <size>" phrase an operator must retype."""
    name = Path(device).name
    try:
        size = int(disk_info.get("SIZE", ""))
    except (TypeError, ValueError):
        die(f"could not determine the size of {device}; refusing to confirm")
    for unit, scale in (("t", 1024**4), ("g", 1024**3), ("m", 1024**2)):
        if size >= scale:
            return f"{name} {round(size / scale)}{unit}"
    return f"{name} {size}b"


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


def valid_hostname(name: str) -> bool:
    if not name or len(name) > 253:
        return False
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    return bool(re.fullmatch(rf"{label}(?:\.{label})*", name))


def resolve_roles(
    requested: str | None, auto_roles: list[str]
) -> tuple[list[str], bool]:
    """Return validated, deduplicated roles and whether they were overridden."""
    if requested is not None:
        raw_roles = [role for role in re.split(r"[\s,]+", requested) if role]
        roles_override = True
    else:
        raw_roles = auto_roles
        roles_override = False

    roles: list[str] = []
    seen: set[str] = set()
    for role in raw_roles:
        if not re.match(r"^[A-Za-z0-9_.-]+$", role) or ".." in role:
            die(f"invalid role name: {role!r}")
        if role not in seen:
            seen.add(role)
            roles.append(role)
    return roles, roles_override


def resolve_admin_console(args: argparse.Namespace) -> list[str]:
    """Reject contradictory flags and resolve the Admin Console PR set."""
    if args.no_admin_console and args.admin_console_pr:
        die("--admin-console-pr cannot be combined with --no-admin-console")
    prs = resolve_admin_console_pr_set(args.admin_console_pr)
    check_pr_merges(prs, enabled=not args.skip_merge_check)
    return prs.refs


def load_cloudinit(args: argparse.Namespace, hostname: str) -> tuple[str, str]:
    """Read and hostname-rewrite cloud-init user-data and network-config."""
    user_data_path = Path(args.cloudinit_userdata).expanduser()
    network_path = Path(args.cloudinit_networkconfig).expanduser()
    for path in (user_data_path, network_path):
        if not path.is_file():
            die(f"missing {path}")
    return (
        rewrite_user_data(user_data_path.read_text(encoding="utf-8"), hostname),
        network_path.read_text(encoding="utf-8"),
    )


def resolve_post_user(
    args: argparse.Namespace, user_data: str, profile: str
) -> str:
    post_user = args.post_user or parse_post_user(user_data, profile)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", post_user):
        die(f"invalid post-boot user name: {post_user!r}")
    return post_user


def cloudinit_meta_data(hostname: str) -> str:
    return (
        f"instance-id: iiab-deploy-{hostname}-{int(time.time())}\n"
        f"local-hostname: {hostname}\n"
    )


def confirm_target(
    args: argparse.Namespace, expected: str, prompt: str
) -> None:
    if args.yes or args.dry_run:
        return
    if not sys.stdin.isatty():
        die("refusing to overwrite without --yes (stdin is not a TTY)")
    if input(prompt).strip() != expected:
        die("confirmation did not match; aborted")


def run_local_mode(args: argparse.Namespace) -> int:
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
    admin_console_refs = resolve_admin_console(args)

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
    user_data, network_config = load_cloudinit(args, hostname)
    network_config = normalize_local_network_config(network_config)
    post_user = resolve_post_user(args, user_data, profile)
    meta_data = cloudinit_meta_data(hostname)

    roles, roles_override = resolve_roles(args.roles, pr.auto_roles)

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
    token = device_confirm_token(device, disk_info)
    confirm_target(args, token, f"Type '{token}' to confirm: ")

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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    epilog = textwrap.dedent(
        """\
        Examples:
          %(prog)s --local-device /dev/disk/by-path/... \
              --image ~/Downloads/raspios.img.xz 4543 --yes
          %(prog)s --local-device /dev/sdm \
              --image https://example.com/release/raspios.img.zst 4543

        The device is written with a raw Raspberry Pi OS (or other prepared)
        image, then cloud-init and the IIAB first-boot payload are injected.
        The PR's changed roles are detected from its changed files; --roles
        overrides that list.
        """
    )
    p = argparse.ArgumentParser(
        description=(
            "Write an IIAB image to a local USB/microSD device and install "
            "IIAB from a PR on first boot."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    p.add_argument(
        "pr",
        help=(
            "PR number(s), comma-separated (4543,4544), or full "
            "github.com/.../pull/4543 URL(s)"
        ),
    )
    p.add_argument(
        "--local-device",
        required=True,
        help="write the image to this whole USB/microSD block device",
    )
    p.add_argument(
        "--image",
        required=True,
        help=(
            "raw image: a local .img/.xz/.gz/.zst file or an http(s) URL"
        ),
    )
    p.add_argument(
        "--disable-verify",
        action="store_true",
        help="skip image checksum verification and checksum lookup",
    )
    p.add_argument(
        "--yes", action="store_true", help="do not ask for device confirmation"
    )
    p.add_argument(
        "--hostname", help="hostname for the new system (default: box)"
    )
    p.add_argument(
        "--profile",
        choices=("auto", "rpi", "ubuntu"),
        default="auto",
        help="image profile (default: rpi)",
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
        help="user created by cloud-init (default: from user-data)",
    )
    p.add_argument(
        "--cache-dir",
        default=CACHE_DIR,
        help=(
            "remote image cache "
            f"(default: {CACHE_DIR}; images go in its images/ subdir)"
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
        "--no-module-tests",
        action="store_true",
        help="do not run modules/tests/get_curl.yml when modules/ changed",
    )
    p.add_argument(
        "--skip-merge-check",
        action="store_true",
        help="do not test whether the requested PRs merge cleanly before flashing",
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
        "--dry-run",
        action="store_true",
        help="resolve and validate everything, but do not touch the device",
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
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args: argparse.Namespace | None = None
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
        return run_local_mode(args)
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


if __name__ == "__main__":
    sys.exit(main())
