#!/usr/bin/env python3
"""Build current LibreMesh Selector images and stage them with a config rollback."""

from __future__ import annotations

import argparse
import hashlib
import gzip
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SELECTOR = "https://firmware-selector.libremesh.org"
DEFAULT_EXTRAS_FILE = ROOT / "firmware-selector-packages.txt"
MODEL_FIXES_DIR = ROOT / "fixes"
RADIO_RECOVERY_INIT = Path("etc/init.d/picot-radio-recovery")
RADIO_RECOVERY_SCRIPT = Path("usr/sbin/picot-radio-recovery")
RADIO_RECOVERY_CONFIG = Path("etc/config/picot-radio-recovery")
RADIO_RECOVERY_LINK = Path("etc/rc.d/S99picot-radio-recovery")
DEFAULT_PASS_FILE = Path(os.environ.get("PICOT_PASS_FILE", ROOT / ".pass")).expanduser()
DEFAULT_FIRMWARE_OUTPUT = (
    Path.home() / ".local" / "share" / "libremesh-deploy" / "firmware-output"
    if os.environ.get("WSL_DISTRO_NAME") else ROOT / "firmware-output"
)
VLAN_SCRIPT = ROOT / "apply-libremesh-vlans.sh"
VLAN_RECOVERY_SCRIPT = ROOT / "picot-vlan-recovery"
AUTOWAN_SCRIPT = ROOT / "picot-autowan"
AUTOWAN_INIT = ROOT / "picot-autowan.init"
AUTOWAN_GUARD_INIT = ROOT / "picot-autowan-guard.init"
AUTOWAN_PACKAGES = ("watchping", "babeld-auto-gw-mode", "flock", "coreutils-timeout")
USER_AGENT = "libremesh-deploy/1.0"
DEVICES = {
    "redmi-ax6000-ubootmod": {
        "profile": "xiaomi_redmi-router-ax6000-ubootmod",
        "target": "mediatek/filogic",
        "board": "xiaomi,redmi-router-ax6000-ubootmod",
    },
    "aruba-ap-303": {
        "profile": "aruba_ap-303",
        "target": "ipq40xx/generic",
        "board": "aruba,ap-303",
    },
}


class DeployError(Exception):
    pass


def sysupgrade_background_command(remote_image: str) -> str:
    return (
        "trap '' HUP; (sleep 2; exec sysupgrade -c -v "
        + shlex.quote(remote_image)
        + ") >/tmp/libremesh-sysupgrade.log 2>&1 </dev/null &"
    )


def _ssh_command(program: str) -> list[str]:
    command = [program, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    # Optional alternate ssh_config (used by the emulator testbed); the
    # security options above always stay in force.
    config = os.environ.get("LIBREMESH_SSH_CONFIG")
    if config:
        command[1:1] = ["-F", config]
    return command


SSH_CMD = _ssh_command("ssh")
SCP_CMD = [*_ssh_command("scp"), "-O"]


def normalize_board(name: str) -> str:
    return name.strip().replace(",", "_")


def resolve_device(name: str, target: str | None = None) -> dict:
    """Return a device description from a shortcut alias or any OpenWrt name.

    Any OpenWrt board name (aruba,ap-303) or Selector profile id (aruba_ap-303)
    is accepted; the build target is discovered from the Selector when omitted.
    """
    if name in DEVICES:
        return dict(DEVICES[name])
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9,_.+-]*", name):
        raise DeployError(f"Invalid device name: {name!r}")
    if target is not None and not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_-]+", target):
        raise DeployError(f"Invalid --target: {target!r}")
    return {"profile": normalize_board(name), "target": target, "board": name}


def http_json(url: str, data: dict | None = None, timeout: int = 60) -> tuple[int, dict]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read())
        except (ValueError, OSError):
            payload = {"detail": error.reason}
        return error.code, payload
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise DeployError(f"Request failed for {url}: {error}") from error


def http_text(url: str, timeout: int = 60) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError) as error:
        raise DeployError(f"Request failed for {url}: {error}") from error


def js_fragment(source: str, pattern: str, opening: str) -> str:
    match = re.search(pattern, source)
    if not match:
        raise DeployError(f"Could not read Selector setting matching {pattern!r}")
    start = source.find(opening, match.start())
    if start < 0:
        raise DeployError(f"Malformed Selector setting matching {pattern!r}")
    closing = "]" if opening == "[" else "}"
    depth = 0
    in_string = False
    escaped = False
    for pos in range(start, len(source)):
        char = source[pos]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return source[start : pos + 1]
    raise DeployError(f"Unterminated Selector setting matching {pattern!r}")


def js_literal(source: str, pattern: str, opening: str) -> object:
    fragment = js_fragment(source, pattern, opening)
    fragment = re.sub(r",(\s*[\]}])", r"\1", fragment)
    try:
        return json.loads(fragment)
    except json.JSONDecodeError as error:
        raise DeployError(
            f"Selector setting is not JSON-compatible: {error}"
        ) from error


def selector_config() -> dict:
    source = http_text(f"{SELECTOR}/config.js")
    asu_match = re.search(r'\basu_url\s*:\s*"([^"]+)"', source)
    image_match = re.search(r'\bimage_url\s*:\s*"([^"]+)"', source)
    if not asu_match or not image_match:
        raise DeployError("Selector config is missing its ASU or image URL")

    repo_fragment = js_fragment(source, r"\basu_repositories\s*:", "{")
    repos_obj = {
        entry.group(1): json.loads(entry.group(2))
        for entry in re.finditer(
            r'(?m)^\s*([A-Za-z0-9_]+)\s*:\s*("(?:\\.|[^"])*")\s*,?',
            repo_fragment[1:-1],
        )
    }
    if not repos_obj:
        raise DeployError("Selector ASU repositories are malformed")

    keys = js_literal(source, r"\basu_repository_keys\s*:", "[")
    lm_block = {
        "branches": js_literal(source, r"\bbranches\s*:", "["),
        "default_packages": js_literal(source, r"\bdefault_packages\s*:", "["),
        "generic_save_space": js_literal(source, r"\bgeneric_save_space\s*:", "["),
        "flavors": {
            "default": js_literal(source, r"\bdefault\s*:", "["),
        },
    }
    return {
        "asu_url": asu_match.group(1).rstrip("/"),
        "image_url": image_match.group(1).rstrip("/"),
        "repositories": repos_obj,
        "repository_keys": keys,
        "libremesh": lm_block,
    }


def unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def read_extra_packages(args: argparse.Namespace) -> list[str]:
    packages: list[str] = []
    if not args.no_default_extra_packages:
        if not DEFAULT_EXTRAS_FILE.is_file():
            raise DeployError(f"Extra-package list not found: {DEFAULT_EXTRAS_FILE}")
        for line in DEFAULT_EXTRAS_FILE.read_text(encoding="utf-8").splitlines():
            packages.extend(line.split("#", 1)[0].split())
    for group in args.extra_packages:
        packages.extend(shlex.split(group))
    for package in packages:
        if not re.fullmatch(r"-?[A-Za-z0-9][A-Za-z0-9+_.-]*", package):
            raise DeployError(f"Invalid package name: {package!r}")
    return unique(packages)


def selector_package_changes(version: str, packages: list[str]) -> list[str]:
    changes: list[str] = []
    rules = [
        ("kmod-ath10k-ct-smallbuffers", [
            "-kmod-ath10k", "-kmod-ath10k-ct",
            "-kmod-ath10k-ct-smallbuffers", "kmod-ath10k-smallbuffers",
        ]),
        ("kmod-ath10k-ct", [
            "-kmod-ath10k-ct", "-kmod-ath10k-ct-smallbuffers", "kmod-ath10k",
        ]),
        ("-kmod-ath10k-ct", ["-kmod-ath10k"]),
    ]
    for package in packages:
        for source, replacements in rules:
            if package == source:
                changes.extend(replacements)
        match = re.fullmatch(r"(-?)ath10k-firmware-qca(.*)-ct(.*)", package)
        if match:
            if match.group(1):
                changes.append(f"ath10k-firmware-qca{match.group(2)}")
            else:
                changes.extend(
                    [
                        f"-ath10k-firmware-qca{match.group(2)}-ct{match.group(3)}",
                        f"ath10k-firmware-qca{match.group(2)}",
                    ]
                )
    if re.fullmatch(r"(24\.10\.[0-5]|23\.05\.\d|)", version):
        if "kmod-ath9k" in packages:
            changes.append("wifi-unstuck-wa")
        if "-kmod-ath9k" in packages:
            changes.append("-wifi-unstuck-wa")
    return unique(changes)


def asu_repositories(
    templates: dict, feed_branch: str, version: str, target: str, arch: str
) -> dict[str, str]:
    openwrt_branch_match = re.match(r"^(\d+\.\d+)", version)
    openwrt_branch = openwrt_branch_match.group(1) if openwrt_branch_match else version
    openwrt_feeds_branch = "main" if version == "SNAPSHOT" else openwrt_branch
    target_name, _, subtarget = target.partition("/")
    values = {
        "feed_branch": feed_branch,
        "openwrt_branch": openwrt_branch,
        "openwrt_branch_lime_feeds": openwrt_feeds_branch,
        "openwrt_version": version,
        "openwrt_arch": arch,
        "target": target_name,
        "subtarget": subtarget,
    }
    return {
        name: re.sub(
            r"\{([a-z_]+)\}",
            lambda match: values.get(match.group(1), match.group(0)),
            url,
        )
        for name, url in templates.items()
    }


def fetch_profile(config: dict, version: str, device: dict) -> tuple[dict, dict, dict]:
    if version == "SNAPSHOT":
        base = f"{config['image_url']}/snapshots"
    else:
        base = f"{config['image_url']}/releases/{version}"
    overview = http_json(f"{base}/.overview.json")[1]
    matches = [
        profile
        for profile in overview.get("profiles", [])
        if profile.get("id") == device["profile"]
        and (device["target"] is None or profile.get("target") == device["target"])
    ]
    if len(matches) > 1:
        targets = ", ".join(sorted(str(match.get("target")) for match in matches))
        raise DeployError(
            f"{device['profile']} exists for several targets ({targets}); "
            "choose one with --target"
        )
    if len(matches) != 1:
        raise DeployError(
            f"{device['profile']} is not available in OpenWrt {version}"
            + (f" for {device['target']}" if device["target"] else "")
        )
    device["target"] = matches[0]["target"]
    profile_index = http_json(
        f"{base}/targets/{device['target']}/profiles.json"
    )[1]
    profile = profile_index.get("profiles", {}).get(device["profile"])
    if not profile:
        raise DeployError(f"Profile details missing for {device['profile']}")
    supported = profile.get("supported_devices") or []
    if supported and normalize_board(device["board"]) not in {
        normalize_board(item) for item in supported
    }:
        device["board"] = supported[0]
    return overview, profile_index, profile


def list_devices(args: argparse.Namespace) -> None:
    """Print Selector profiles whose id, vendor or model match every search word."""
    config = selector_config()
    status, versions = http_json(f"{config['image_url']}/.versions.json")
    if status != 200:
        raise DeployError(f"Could not retrieve OpenWrt release list (HTTP {status})")
    version = versions.get("stable_version") if args.version == "latest" else args.version
    if not version or not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise DeployError(f"Invalid or unavailable release version: {version!r}")
    base = (
        f"{config['image_url']}/snapshots"
        if version == "SNAPSHOT"
        else f"{config['image_url']}/releases/{version}"
    )
    status, overview = http_json(f"{base}/.overview.json")
    if status != 200:
        raise DeployError(f"OpenWrt {version} profile list unavailable (HTTP {status})")

    words = " ".join(args.list_devices).lower().split()
    rows = []
    for profile in overview.get("profiles", []):
        titles = [
            " ".join(
                part
                for part in (t.get("vendor"), t.get("model"), t.get("variant"))
                if part
            )
            for t in profile.get("titles", [])
        ]
        haystack = " ".join([profile.get("id", ""), *titles]).lower().replace("-", " ")
        if all(word.replace("-", " ") in haystack for word in words):
            rows.append((profile.get("id", ""), profile.get("target", ""), "; ".join(titles)))
    if not rows:
        raise DeployError(f"No OpenWrt {version} profile matches {' '.join(args.list_devices)!r}")
    print(f"OpenWrt {version} profiles matching '{' '.join(words)}':")
    width = max(len(row[0]) for row in rows)
    for profile_id, target, title in sorted(rows):
        print(f"  {profile_id:<{width}}  {target:<22} {title}")
    print("Use the first column with --device (add --target if one id has several targets).")


def model_fix_files(device: dict, fixes_dir: Path | None = None) -> list[tuple[Path, Path]]:
    target = device["target"]
    profile = device["profile"]
    if not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_-]+", target) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.+-]*", profile
    ):
        raise DeployError("Invalid target or profile for model fixes")
    root = fixes_dir if fixes_dir is not None else MODEL_FIXES_DIR
    for component in (*target.split("/"), profile, "files"):
        if root.is_symlink():
            raise DeployError(f"Model fixes directory must not be a symlink: {root}")
        root = root / component
    if root.is_symlink():
        raise DeployError(f"Model fixes directory must not be a symlink: {root}")
    if not root.exists():
        return []
    if not root.is_dir():
        raise DeployError(f"Model fixes path is not a directory: {root}")
    files = []
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode) or mode & 0o7000:
            raise DeployError(f"Unsupported model fix file or permissions: {path}")
        files.append((path, path.relative_to(root)))
    return files


def has_radio_recovery(device: dict, fix_files: list[tuple[Path, Path]]) -> bool:
    files = {relative: source for source, relative in fix_files}
    components = {RADIO_RECOVERY_INIT, RADIO_RECOVERY_SCRIPT, RADIO_RECOVERY_CONFIG}
    if not files.keys() & components:
        return False
    if (
        device["target"] != "ipq40xx/generic"
        or device["profile"] != "aruba_ap-303"
        or not components <= files.keys()
    ):
        raise DeployError("Radio recovery requires all AP-303 overlay components")
    for path in (RADIO_RECOVERY_INIT, RADIO_RECOVERY_SCRIPT):
        if not files[path].stat().st_mode & 0o111:
            raise DeployError(f"Radio recovery file is not executable: /{path}")
    if RADIO_RECOVERY_LINK in files:
        raise DeployError(f"Model fix conflicts with generated image file: /{RADIO_RECOVERY_LINK}")
    return True


def build_image(args: argparse.Namespace) -> Path | None:
    if args.inject_pass and args.uci_defaults:
        raise DeployError(
            "--inject-pass cannot be combined with --uci-defaults; "
            "credentials are only embedded by the local ImageBuilder path"
        )
    config = selector_config()
    status, versions = http_json(f"{config['image_url']}/.versions.json")
    if status != 200:
        raise DeployError(f"Could not retrieve OpenWrt release list (HTTP {status})")
    version = versions.get("stable_version") if args.version == "latest" else args.version
    if not version or not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise DeployError(f"Invalid or unavailable release version: {version!r}")

    feed_branches = config["libremesh"].get("branches", [])
    if args.feed_branch not in feed_branches:
        raise DeployError(
            f"Unsupported LibreMesh feed branch {args.feed_branch!r}; "
            f"Selector supports: {', '.join(feed_branches)}"
        )
    device = resolve_device(args.device, getattr(args, "target", None))
    overview, profile_index, profile = fetch_profile(config, version, device)
    fixes_dir = getattr(args, "fixes_dir", None)
    if fixes_dir is not None:
        fixes_dir = fixes_dir.expanduser().absolute()
        if not fixes_dir.is_dir():
            raise DeployError(f"Model fixes directory not found: {fixes_dir}")
    fix_files = model_fix_files(device, fixes_dir)
    radio_recovery = has_radio_recovery(device, fix_files)
    packages = unique(
        list(profile_index.get("default_packages", []))
        + list(profile.get("device_packages", []))
    )
    mapped_status, mapped = http_json(f"{SELECTOR}/device_packages.json")
    if mapped_status == 200 and isinstance(mapped, dict):
        mapped_packages = mapped.get(device["profile"], [])
        if not mapped_packages:
            mapped_packages = mapped.get(device["profile"].replace("_", ","), [])
        if isinstance(mapped_packages, list):
            packages.extend(str(item) for item in mapped_packages)
    elif mapped_status != 404:
        raise DeployError(
            f"Could not read Selector device package map (HTTP {mapped_status})"
        )
    packages.extend(config.get("asu_extra_packages", []))
    packages.extend(read_extra_packages(args))
    asu_packages = unique(packages)

    lime_config = config["libremesh"]
    package_sources = unique(
        list(profile_index.get("default_packages", []))
        + list(profile.get("device_packages", []))
    )
    lime_packages = unique(
        list(lime_config.get("default_packages", []))
        + list(lime_config.get("generic_save_space", []))
        + selector_package_changes(version, package_sources)
        + list(lime_config.get("flavors", {}).get("default", []))
    )
    for package in AUTOWAN_PACKAGES:
        if f"-{package}" in asu_packages + lime_packages:
            raise DeployError(f"Auto-WAN requires package {package}; it cannot be removed")
    asu_packages = unique(asu_packages + list(AUTOWAN_PACKAGES))

    target = device["target"]
    arch = profile_index.get("arch_packages")
    if not arch:
        raise DeployError(f"Missing package architecture for {target}")
    request = {
        "profile": device["profile"],
        "target": target,
        "packages": asu_packages + lime_packages,
        "defaults": "",
        "version_code": profile_index.get("version_code", ""),
        "version": version,
        "diff_packages": True,
        "client": "libremesh-deploy/1.0",
        "repositories": asu_repositories(
            config["repositories"], args.feed_branch, version, target, arch
        ),
        "repository_keys": config["repository_keys"],
        "repositories_mode": "append",
    }
    custom_defaults = None
    if args.uci_defaults:
        defaults_path = Path(args.uci_defaults).expanduser().resolve()
        if not defaults_path.is_file():
            raise DeployError(f"UCI-defaults file not found: {defaults_path}")
        custom_defaults = defaults_path.read_text(encoding="utf-8")
        if len(custom_defaults) > 256_000:
            raise DeployError("UCI-defaults file is larger than 256 KB")

    if args.dry_run:
        print(f"Selector stable release: {version}")
        print(f"Device: {args.device} ({target}/{device['profile']})")
        print(f"LibreMesh feed: {args.feed_branch}")
        print(f"OpenWrt packages: {' '.join(asu_packages) or '(none)'}")
        print(f"LibreMesh packages: {' '.join(lime_packages) or '(none)'}")
        print(f"Resolved repositories: {json.dumps(request['repositories'], sort_keys=True)}")
        print(f"Model fixes directory: {fixes_dir or MODEL_FIXES_DIR}")
        print(f"Model fix files: {len(fix_files)}")
        for _, relative in fix_files:
            print(f"  /{relative.as_posix()}")
        if radio_recovery:
            print(f"  /{RADIO_RECOVERY_LINK} -> ../init.d/picot-radio-recovery")
        print("Auto-WAN: included and enabled by default.")
        print("Build method: local ImageBuilder; custom files are not sent to ASU.")
        if args.inject_pass:
            values = read_equipment_pass(args.pass_file, require_vlan_keys=False)
            wifi_keys_from_pass(values)
            hostname = ap_hostname_from_pass(values)
            admin_password = openwrt_admin_password_from_pass(values)
            print(f"LibreMesh hostname template: {hostname}")
            print("Password injection: local ImageBuilder; values are not sent to ASU.")
            print(
                "OpenWrt root password: "
                + ("will be embedded as a local hash." if admin_password else "unchanged.")
            )
        print("Dry run: no image build was requested.")
        return None

    main_key = mesh_key = hostname = admin_password_hash = ""
    if args.inject_pass:
        values = read_equipment_pass(args.pass_file, require_vlan_keys=False)
        main_key, mesh_key = wifi_keys_from_pass(values)
        hostname = ap_hostname_from_pass(values)
        admin_password = openwrt_admin_password_from_pass(values)
        admin_password_hash = (
            hash_openwrt_admin_password(admin_password) if admin_password else ""
        )
    return build_local_image(
        args=args,
        config=config,
        device=device,
        version=version,
        packages=asu_packages + lime_packages,
        repositories=request["repositories"],
        main_key=main_key,
        mesh_key=mesh_key,
        hostname=hostname,
        admin_password_hash=admin_password_hash,
        fix_files=fix_files,
        custom_defaults=custom_defaults,
    )

def create_failsafe_archive(failsafe_dir: Path) -> Path:
    config_dir = failsafe_dir.expanduser().resolve() / "etc" / "config"
    if not config_dir.is_dir():
        raise DeployError(f"Failsafe config directory missing: {config_dir}")
    for required in ("network", "wireless", "lime-node", "firewall", "dhcp"):
        if not (config_dir / required).is_file():
            raise DeployError(f"Failsafe backup is missing etc/config/{required}")
    handle, archive_name = tempfile.mkstemp(prefix="picot0-config-", suffix=".tar.gz")
    os.close(handle)
    archive_path = Path(archive_name)
    with tarfile.open(archive_path, "w:gz") as archive:
        paths = [config_dir] + sorted(config_dir.iterdir())
        for path in paths:
            if path.is_symlink() or (path != config_dir and not path.is_file()):
                raise DeployError(f"Unexpected non-regular failsafe entry: {path}")
            info = archive.gettarinfo(str(path), arcname=f"etc/config/{path.name}" if path != config_dir else "etc/config")
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            if path.is_file():
                with path.open("rb") as source:
                    archive.addfile(info, source)
            else:
                archive.addfile(info)
    return archive_path


def run_command(
    command: list[str], *, check: bool = True, capture: bool = False
) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            command, check=False, capture_output=capture, text=capture
        )
    except FileNotFoundError as error:
        raise DeployError(f"Required command not found: {command[0]}") from error
    if check and result.returncode:
        raise DeployError(
            f"Command failed with exit status {result.returncode}: "
            f"{shlex.join(command[:4])}"
        )
    return result


def ssh(host: str, remote_command: str) -> None:
    run_command([
        *SSH_CMD,
        host, remote_command,
    ])


REMOTE_BOARD_CMD = (
    "board=$(ubus call system board 2>/dev/null | "
    "jsonfilter -e '@.board_name' 2>/dev/null || true); "
    "[ -n \"$board\" ] || board=$(cat /tmp/sysinfo/board_name 2>/dev/null || true); "
)


def check_remote_board(host: str, device: dict) -> str:
    wanted = normalize_board(device["board"])
    result = run_command(
        [
            *SSH_CMD,
            host, "set -eu; " + REMOTE_BOARD_CMD + "printf '%s' \"$board\"",
        ],
        capture=True,
    )
    board = result.stdout.strip()
    if normalize_board(board) != wanted:
        raise DeployError(
            f"Wrong board on {host}: device reports {board or 'nothing'!r}, "
            f"expected {device['board']!r}"
        )
    return board


def read_vlan_enabled(path: Path) -> bool:
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError as error:
        raise DeployError(f"Could not read VLAN config: {path}") from error
    settings = re.findall(
        r"^\s*option\s+enabled\s+(['\"])([01])\1\s*(?:#.*)?$",
        contents,
        re.MULTILINE,
    )
    if len(settings) != 1:
        raise DeployError("VLAN config must set option enabled to 0 or 1 exactly once")
    return settings[0][1] == "1"


def read_equipment_pass(path: Path, require_vlan_keys: bool = True) -> dict[str, str]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise DeployError(
            f"Private password file not found: {path}. "
            f"Copy {ROOT / '.pass.example'} to {DEFAULT_PASS_FILE} and fill it in."
        )
    if sys.platform != "win32" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise DeployError(
            f"Password file must be private; run chmod 600 {path}"
        )
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.rstrip("\r")
        if not line or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise DeployError(f"Invalid .pass entry on line {line_number}; expected NAME=VALUE")
        name, value = line.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or name in values:
            raise DeployError(f"Invalid or duplicate .pass entry name on line {line_number}")
        values[name] = value
    for name in ("IOT_WIFI_KEY", "GUEST_WIFI_KEY"):
        value = values.get(name, "")
        if not value and not require_vlan_keys:
            continue
        if not 8 <= len(value) <= 63 or not value.isascii() or any(
            ord(char) < 32 or ord(char) > 126 for char in value
        ):
            raise DeployError(f"{name} in .pass must be 8-63 printable ASCII characters")
    return values


def wifi_keys_from_pass(values: dict[str, str]) -> tuple[str, str]:
    result = []
    for name in ("MAIN_WIFI_KEY", "MESH_WIFI_KEY"):
        value = values.get(name, "")
        if not 8 <= len(value) <= 63 or not value.isascii() or any(
            ord(char) < 32 or ord(char) > 126 for char in value
        ):
            raise DeployError(f"{name} in .pass must be 8-63 printable ASCII characters")
        result.append(value)
    return result[0], result[1]


def ap_hostname_from_pass(values: dict[str, str]) -> str:
    hostname = values.get("AP_HOSTNAME", "")
    valid_hostname = re.fullmatch(
        r"(?:[A-Za-z0-9]|%M[1-6]|%H)(?:[A-Za-z0-9.-]|%M[1-6]|%H)*",
        hostname,
    )
    if (
        not hostname
        or len(hostname) > 63
        or not valid_hostname
        or hostname.endswith(("-", "."))
    ):
        raise DeployError(
            "AP_HOSTNAME in .pass must be 1-63 characters using hostname "
            "characters and optional LibreMesh %M1-%M6 or %H tokens"
        )
    return hostname


def openwrt_admin_password_from_pass(values: dict[str, str]) -> str:
    password = values.get("OPENWRT_ADMIN_PASSWORD", "")
    if password and (
        not 8 <= len(password) <= 128
        or not password.isascii()
        or any(ord(char) < 32 or ord(char) > 126 for char in password)
    ):
        raise DeployError(
            "OPENWRT_ADMIN_PASSWORD in .pass must be 8-128 printable ASCII characters"
        )
    return password


def hash_openwrt_admin_password(password: str) -> str:
    openssl = shutil.which("openssl")
    if not openssl:
        raise DeployError(
            "Setting OPENWRT_ADMIN_PASSWORD requires OpenSSL on the build computer"
        )
    result = subprocess.run(
        [openssl, "passwd", "-6", "-stdin"],
        input=password + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise DeployError("OpenSSL could not hash OPENWRT_ADMIN_PASSWORD")
    password_hash = result.stdout.strip()
    if not re.fullmatch(r"\$6\$[A-Za-z0-9./]+\$[A-Za-z0-9./]+", password_hash):
        raise DeployError("OpenSSL returned an invalid SHA-512 password hash")
    return password_hash


def root_password_update_commands(password_hash: str) -> list[str]:
    if not password_hash:
        return []
    awk_program = (
        'BEGIN { OFS=":" } '
        '$1 == "root" { $2=password_hash; changed=1 } '
        '{ print } END { if (!changed) exit 1 }'
    )
    return [
        '[ -f /etc/shadow ] || { echo "Root password database not found." >&2; exit 1; }',
        'shadow_tmp="/etc/shadow.picot.$$"',
        (
            f"awk -F: -v password_hash={shlex.quote(password_hash)} "
            f"{shlex.quote(awk_program)} /etc/shadow > \"$shadow_tmp\" "
            '|| { rm -f "$shadow_tmp"; echo "Could not update root password." >&2; exit 1; }'
        ),
        'chown 0:0 "$shadow_tmp"',
        'chmod 600 "$shadow_tmp"',
        'mv -f "$shadow_tmp" /etc/shadow',
    ]


def lime_node_uci_commands(
    main_key: str, mesh_key: str, hostname: str
) -> list[str]:
    settings = {
        "ap_ssid": "villapicot",
        "ap_key": main_key,
        "ap_encryption": "psk2",
        "apname_ssid": "villapicot",
        "apname_key": main_key,
        "apname_encryption": "psk2",
        "ieee80211s_mesh_id": "picotMESH",
        "ieee80211s_encryption": "psk2+aes",
        "ieee80211s_key": mesh_key,
    }
    lines = [
        "uci set lime-node.system=lime",
        f"uci set {shlex.quote(f'lime-node.system.hostname={hostname}')}",
        "uci set lime-node.wifi=lime",
        "uci -q delete lime-node.wifi.modes || true",
        "uci add_list lime-node.wifi.modes=ap",
        "uci add_list lime-node.wifi.modes=apname",
        "uci add_list lime-node.wifi.modes=ieee80211s",
    ]
    lines.extend(
        f"uci set {shlex.quote(f'lime-node.wifi.{name}={value}')}"
        for name, value in settings.items()
    )
    lines.append("uci commit lime-node")
    return "\n".join(lines)


def build_lime_wifi_defaults(
    main_key: str, mesh_key: str, hostname: str, admin_password_hash: str = ""
) -> str:
    return "\n".join(
        [
            "#!/bin/sh",
            "set -eu",
            lime_node_uci_commands(main_key, mesh_key, hostname),
            *root_password_update_commands(admin_password_hash),
            "exit 0",
            "",
        ]
    )


def build_lime_wifi_recovery(
    main_key: str,
    mesh_key: str,
    hostname: str,
    admin_password_hash: str = "",
) -> str:
    prompt = (
        "This will update LibreMesh config and root password; network access may drop."
        if admin_password_hash
        else "This will regenerate LibreMesh Wi-Fi config and may disconnect the network."
    )
    backup_shadow = (
        [
            '[ -f /etc/shadow ] || { echo "Root password database not found." >&2; exit 1; }',
            'cp -p /etc/shadow "$backup_dir/shadow"',
        ]
        if admin_password_hash
        else []
    )
    return "\n".join(
        [
            "#!/bin/sh",
            "set -eu",
            '[ "$(id -u)" -eq 0 ] || { echo "Run this command as root." >&2; exit 1; }',
            'for command in uci lime-config lime-apply wifi; do',
            '    command -v "$command" >/dev/null 2>&1 || { echo "Required command not found: $command" >&2; exit 1; }',
            "done",
            f"printf '%s\\n' {shlex.quote(prompt)}",
            'printf "%s" "Type APPLY to continue: "',
            'IFS= read -r answer || exit 1',
            '[ "$answer" = APPLY ] || { echo "Cancelled."; exit 1; }',
            "umask 077",
            'backup_dir="/root/picot-wifi-config-backup-$(date +%Y%m%d-%H%M%S)"',
            'mkdir -m 700 "$backup_dir"',
            'for name in lime-node network wireless; do',
            '    [ ! -f "/etc/config/$name" ] || cp -p "/etc/config/$name" "$backup_dir/$name"',
            "done",
            *backup_shadow,
            'printf "Previous config files saved under %s\\n" "$backup_dir"',
            lime_node_uci_commands(main_key, mesh_key, hostname),
            *root_password_update_commands(admin_password_hash),
            "lime-config",
            "lime-apply",
            "/etc/init.d/network restart",
            "wifi reload",
            'if [ -x /usr/sbin/picot-radio-recovery ] && [ -x /etc/init.d/picot-radio-recovery ]; then',
            "    /etc/init.d/picot-radio-recovery enable",
            "    /etc/init.d/picot-radio-recovery restart",
            "fi",
            'echo "LibreMesh Wi-Fi configuration applied."',
            "",
        ]
    )


def local_imagebuilder_dir(
    args: argparse.Namespace, config: dict, version: str, target: str
) -> tuple[Path, str]:
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise DeployError(
            "Local credential injection requires the Linux x86_64 OpenWrt ImageBuilder"
        )
    if args.imagebuilder_dir:
        builder = args.imagebuilder_dir.expanduser().resolve()
        if not (builder / "Makefile").is_file():
            raise DeployError(f"ImageBuilder Makefile not found in {builder}")
        version_file = builder / "include" / "version.mk"
        if not version_file.is_file() or not re.search(
            rf"^VERSION_NUMBER:=[^\n]*{re.escape(version)}",
            version_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        ):
            raise DeployError(
                f"ImageBuilder at {builder} is not for OpenWrt {version}"
            )
        return builder, ""

    target_name, subtarget = target.split("/", 1)
    archive_name = (
        f"openwrt-imagebuilder-{version}-{target_name}-{subtarget}."
        "Linux-x86_64.tar.zst"
    )
    base_url = (
        f"{config['image_url'].rstrip('/')}/releases/{version}/targets/"
        f"{target_name}/{subtarget}/"
    )
    archive_url = urllib.parse.urljoin(base_url, archive_name)
    cache_root = Path.home() / ".cache" / "libremesh-deploy" / "imagebuilder"
    cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    builder = cache_root / archive_name.removesuffix(".tar.zst")
    if (builder / "Makefile").is_file():
        return builder, archive_url

    manifest_request = urllib.request.Request(
        urllib.parse.urljoin(base_url, "sha256sums"),
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(manifest_request, timeout=60) as response:
            manifest = response.read().decode("ascii")
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeError) as error:
        raise DeployError(f"Could not retrieve ImageBuilder checksums: {error}") from error
    expected_hash = None
    for line in manifest.splitlines():
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if match and Path(match.group(2).lstrip("*")).name == archive_name:
            expected_hash = match.group(1).lower()
            break
    if not expected_hash:
        raise DeployError(f"No SHA-256 entry for {archive_name}")

    archive_path = cache_root / archive_name
    temporary_archive = archive_path.with_suffix(archive_path.suffix + ".part")
    archive_request = urllib.request.Request(
        archive_url, headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(archive_request, timeout=180) as response:
            with temporary_archive.open("wb") as output:
                shutil.copyfileobj(response, output)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        temporary_archive.unlink(missing_ok=True)
        raise DeployError(f"Could not download ImageBuilder: {error}") from error
    actual_hash = hashlib.sha256(temporary_archive.read_bytes()).hexdigest()
    if actual_hash != expected_hash:
        temporary_archive.unlink(missing_ok=True)
        raise DeployError(
            f"ImageBuilder checksum mismatch: expected {expected_hash}, received {actual_hash}"
        )
    temporary_archive.replace(archive_path)

    try:
        with tempfile.TemporaryDirectory(
            prefix="libremesh-imagebuilder-", dir=cache_root
        ) as extraction_dir:
            result = subprocess.run(
                ["tar", "--zstd", "-xf", str(archive_path), "-C", extraction_dir],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                raise DeployError(
                    "Could not extract ImageBuilder: "
                    + (result.stderr.strip() or f"tar exited {result.returncode}")
                )
            roots = [
                path for path in Path(extraction_dir).iterdir()
                if path.is_dir() and (path / "Makefile").is_file()
            ]
            if len(roots) != 1:
                raise DeployError("ImageBuilder archive did not contain one build tree")
            shutil.move(str(roots[0]), str(builder))
    except FileExistsError as error:
        raise DeployError(f"ImageBuilder cache path already exists: {builder}") from error
    return builder, archive_url


def build_local_image(
    args: argparse.Namespace,
    config: dict,
    device: dict,
    version: str,
    packages: list[str],
    repositories: dict[str, str],
    main_key: str,
    mesh_key: str,
    hostname: str,
    admin_password_hash: str,
    fix_files: list[tuple[Path, Path]],
    custom_defaults: str | None,
) -> Path:
    if not shutil.which("gawk"):
        raise DeployError(
            "Local ImageBuilder requires GNU awk; install the gawk package and retry"
        )
    builder, imagebuilder_url = local_imagebuilder_dir(
        args, config, version, device["target"]
    )
    repo_file = builder / "repositories"
    if not repo_file.is_file():
        raise DeployError(f"ImageBuilder repositories file not found: {repo_file}")
    repo_lines = repo_file.read_text(encoding="utf-8").splitlines()
    for url in repositories.values():
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "downloads.openwrt.org",
            "feed.libremesh.org",
        }:
            raise DeployError(f"Unexpected package repository URL: {url}")
        if url not in repo_lines:
            repo_lines.append(url)
    repo_file.write_text("\n".join(repo_lines) + "\n", encoding="utf-8")

    keys_dir = builder / "keys"
    keys_dir.mkdir(exist_ok=True)
    saved_key = False
    for index, key in enumerate(config.get("repository_keys", [])):
        if not isinstance(key, str):
            continue
        key = key.strip()
        if key.startswith("-----BEGIN PUBLIC KEY-----"):
            (keys_dir / f"libremesh-feed-{index}.pem").write_text(
                key + "\n", encoding="ascii"
            )
            saved_key = True
        elif re.fullmatch(r"[A-Za-z0-9+/=]+", key):
            (keys_dir / f"libremesh-feed-{index}.pub").write_text(
                key + "\n", encoding="ascii"
            )
            saved_key = True
    if not saved_key:
        raise DeployError("Selector did not provide a package feed signing key")

    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    fix_metadata = []
    target_name, subtarget = device["target"].split("/", 1)
    image_dir = builder / "bin" / "targets" / target_name / subtarget
    before_build = {
        path.name: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in image_dir.iterdir() if path.is_file()
    } if image_dir.is_dir() else {}
    with tempfile.TemporaryDirectory(prefix="libremesh-image-build-") as build_dir:
        overlay = Path(build_dir) / "files"
        overlay.mkdir()
        for source, relative in fix_files:
            destination = overlay / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            fix_metadata.append({
                "path": "/" + relative.as_posix(),
                "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
            })

        if has_radio_recovery(device, fix_files):
            link = overlay / RADIO_RECOVERY_LINK
            if link.exists() or link.is_symlink():
                raise DeployError(f"Model fix conflicts with generated image file: /{RADIO_RECOVERY_LINK}")
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to("../init.d/picot-radio-recovery")
            fix_metadata.append({
                "path": "/" + RADIO_RECOVERY_LINK.as_posix(),
                "symlink": "../init.d/picot-radio-recovery",
            })

        def write_generated(relative: str, content: str) -> None:
            destination = overlay / relative
            if destination.exists() or destination.is_symlink():
                raise DeployError(f"Model fix conflicts with generated image file: /{relative}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
            destination.chmod(0o700)

        for source, relative in (
            (AUTOWAN_SCRIPT, "usr/sbin/picot-autowan"),
            (AUTOWAN_INIT, "etc/init.d/picot-autowan"),
            (AUTOWAN_GUARD_INIT, "etc/init.d/picot-autowan-guard"),
        ):
            if not source.is_file():
                raise DeployError(f"Missing file: {source}")
            write_generated(relative, source.read_text(encoding="utf-8"))
            (overlay / relative).chmod(0o755)
        write_generated("etc/config/picot-autowan", "config autowan 'settings'\n\toption enabled '1'\n")
        (overlay / "etc/config/picot-autowan").chmod(0o644)
        autowan_link = overlay / "etc/rc.d/S95picot-autowan"
        if autowan_link.exists() or autowan_link.is_symlink():
            raise DeployError("Model fix conflicts with generated image file: /etc/rc.d/S95picot-autowan")
        autowan_link.parent.mkdir(parents=True, exist_ok=True)
        autowan_link.symlink_to("../init.d/picot-autowan")
        guard_link = overlay / "etc/rc.d/S94picot-autowan-guard"
        if guard_link.exists() or guard_link.is_symlink():
            raise DeployError("Model fix conflicts with generated image file: /etc/rc.d/S94picot-autowan-guard")
        guard_link.symlink_to("../init.d/picot-autowan-guard")

        if args.inject_pass:
            write_generated(
                "etc/uci-defaults/90zz-lime-wifi",
                build_lime_wifi_defaults(main_key, mesh_key, hostname, admin_password_hash),
            )
            write_generated(
                "usr/sbin/autoadvancedlimeconfig-configure",
                build_lime_wifi_recovery(main_key, mesh_key, hostname, admin_password_hash),
            )
        if custom_defaults is not None:
            write_generated("etc/uci-defaults/99-custom-defaults", custom_defaults)
        command = [
            "make",
            "-j2",
            "image",
            f"PROFILE={device['profile']}",
            f"PACKAGES={' '.join(unique(packages))}",
            f"FILES={overlay}",
        ]
        env = os.environ.copy()
        # ImageBuilder splits PATH on whitespace before invoking find -execdir.
        env["PATH"] = os.pathsep.join(
            item for item in env.get("PATH", "").split(os.pathsep)
            if os.path.isabs(item) and not re.search(r"\s", item)
        )
        if not env["PATH"]:
            raise DeployError("No safe ImageBuilder PATH entries remain")
        builder_makefile = builder / "Makefile"
        if builder_makefile.is_file() and "awk -F= '{print $$2; exit}'" in builder_makefile.read_text(encoding="utf-8"):
            # Some ImageBuilders include the next APK tag in an ABI suffix.
            # Run their prerequisite checks before injecting the make override:
            # the checks invoke isolated make processes of their own.
            try:
                prereq = subprocess.run(
                    ["make", "-j2", "staging_dir/host/.prereq-build"],
                    cwd=builder, capture_output=True, text=True,
                    timeout=args.build_timeout, check=False, env=env,
                )
            except subprocess.TimeoutExpired as error:
                raise DeployError("Local ImageBuilder prerequisite check timed out") from error
            if prereq.returncode:
                raise DeployError(
                    "Local ImageBuilder prerequisite check failed: "
                    + (prereq.stdout + "\n" + prereq.stderr).strip()[-3000:]
                )
            abi_fix = Path(build_dir) / "abi-fix.mk"
            abi_fix.write_text(
                "override define GetABISuffix\n"
                "$(shell $(APK) query --fields tags --match provides $(1) | "
                "awk '{for (i=1; i<=NF; i++) if ($$i ~ /^openwrt:abiversion=/) "
                "{sub(/^openwrt:abiversion=/, \"\", $$i); print $$i; exit}}')\n"
                "endef\n",
                encoding="utf-8",
            )
            env["MAKEFILES"] = " ".join(filter(None, (env.get("MAKEFILES", ""), str(abi_fix))))
        print("Building locally with the matching OpenWrt ImageBuilder.")
        print("Custom image files stay local; do not share sensitive images.")
        if args.inject_pass:
            print("Wi-Fi and mesh credentials stay local; do not share the resulting image.")
            if admin_password_hash:
                print("The OpenWrt root password is embedded as a hash.")
        try:
            result = subprocess.run(
                command,
                cwd=builder,
                capture_output=True,
                text=True,
                timeout=args.build_timeout,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired as error:
            raise DeployError("Local ImageBuilder timed out") from error
        if result.returncode:
            details = result.stdout + "\n" + result.stderr
            for secret in (main_key, mesh_key, admin_password_hash):
                if secret:
                    details = details.replace(secret, "[redacted]")
            raise DeployError(
                "Local ImageBuilder failed: "
                + details.strip()[-3000:]
            )

    image_type = getattr(args, "image_type", "sysupgrade")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", image_type):
        raise DeployError(f"Invalid image type: {image_type!r}")
    manifest_names = None
    available_types = set()
    manifest_path = image_dir / "profiles.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            images = manifest["profiles"][device["profile"]]["images"]
            if not isinstance(images, list):
                raise ValueError("images is not a list")
            available_types = {
                item["type"] for item in images
                if isinstance(item, dict) and isinstance(item.get("type"), str)
            }
            manifest_names = {
                item["name"] for item in images
                if isinstance(item, dict) and item.get("type") == image_type
                and isinstance(item.get("name"), str)
                and re.fullmatch(r"[A-Za-z0-9._+-]+", item["name"])
            }
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise DeployError(f"Invalid ImageBuilder profile metadata: {manifest_path}") from error
    candidates = []
    if image_dir.is_dir():
        for path in image_dir.iterdir():
            if not path.is_file():
                continue
            if (path.stat().st_mtime_ns, path.stat().st_size) == before_build.get(path.name):
                continue
            if manifest_names is not None:
                if path.name in manifest_names:
                    candidates.append(path)
            elif (device["profile"] in path.name
                  and re.search(rf"-{re.escape(image_type)}(?:[-.]|$)", path.name)
                  and re.search(r"\.(?:bin|itb|img|img\.gz|tar|tar\.gz|ubi)$", path.name)):
                candidates.append(path)
    if image_type != "sysupgrade" and len(candidates) > 1:
        candidates = [path for path in candidates if "squashfs" in path.name] or candidates
    if len(candidates) != 1:
        raise DeployError(
            f"Expected one newly built local {image_type} image for {device['profile']}, "
            f"found {len(candidates)} in {image_dir}"
            + (f"; built types: {', '.join(sorted(available_types))}" if available_types else "")
        )
    image_name = candidates[0].name
    suffix = next(
        (ending for ending in (".img.gz", ".tar.gz") if image_name.endswith(ending)),
        candidates[0].suffix,
    )
    label = "with-pass" if args.inject_pass else "custom"
    output = output_dir / f"{image_name.removesuffix(suffix)}-{label}{suffix}"
    temporary = output.with_suffix(output.suffix + ".part")
    shutil.copyfile(candidates[0], temporary)
    try:
        temporary.chmod(0o600)
    except OSError as error:
        temporary.unlink(missing_ok=True)
        raise DeployError(
            "Cannot protect the image with owner-only permissions; "
            "choose --output-dir on a filesystem that supports chmod"
        ) from error
    temporary.replace(output)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    metadata = {
        "device": args.device,
        "board": device["board"],
        "profile": device["profile"],
        "target": device["target"],
        "openwrt_version": version,
        "libremesh_feed": args.feed_branch,
        "extra_packages": read_extra_packages(args),
        "image": output.name,
        "sha256": digest,
        "build_method": "local ImageBuilder",
        "credentials_embedded": bool(args.inject_pass),
        "autowan_enabled_by_default": True,
        "image_type": image_type,
        "model_fixes": fix_metadata,
        "custom_defaults_sha256": (
            hashlib.sha256(custom_defaults.encode("utf-8")).hexdigest()
            if custom_defaults is not None else None
        ),
        "imagebuilder_url": imagebuilder_url,
    }
    metadata_path = output_dir / f"{output.name}.build.json"
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    metadata_path.chmod(0o600)
    print(f"Built local image: {output}")
    print(f"SHA-256: {digest}")
    if args.inject_pass:
        print("The image contains readable network credentials; keep it private.")
    return output


def configure_vlans(args: argparse.Namespace) -> None:
    device = resolve_device(args.device, getattr(args, "target", None))
    disable_config: Path | None = None
    if args.disable:
        if args.config:
            raise DeployError("--disable and --config cannot be combined")
        handle, name = tempfile.mkstemp(prefix="libremesh-vlan-off-", suffix=".conf")
        with os.fdopen(handle, "w", encoding="ascii") as output:
            output.write("config vlan 'settings'\n\toption enabled '0'\n\toption role 'edge'\n")
        disable_config = Path(name)
        config_path = disable_config
        pass_values: dict[str, str] = {}
    else:
        if not args.config:
            raise DeployError("--config is required unless --disable is used")
        config_path = args.config.expanduser().resolve()
        if not config_path.is_file():
            raise DeployError(f"VLAN config file not found: {config_path}")
        pass_values = read_equipment_pass(
            args.pass_file, require_vlan_keys=read_vlan_enabled(config_path)
        )
    try:
        _configure_vlans(args, device, config_path, pass_values)
    finally:
        if disable_config:
            disable_config.unlink(missing_ok=True)


def _configure_vlans(
    args: argparse.Namespace, device: dict, config_path: Path, pass_values: dict[str, str]
) -> None:
    if not VLAN_SCRIPT.is_file():
        raise DeployError(f"VLAN apply script not found: {VLAN_SCRIPT}")
    if not VLAN_RECOVERY_SCRIPT.is_file():
        raise DeployError(f"VLAN boot recovery script not found: {VLAN_RECOVERY_SCRIPT}")

    remote_dir = "/root/libremesh-failsafe"
    remote_script = f"{remote_dir}/apply-libremesh-vlans.sh"
    remote_config = f"{remote_dir}/picot-vlan.conf.upload"
    remote_pass = f"{remote_dir}/equipment.pass.upload"

    def cleanup_remote_uploads() -> str:
        cleanup = run_command(
            [
                *SSH_CMD,
                args.host,
                f"rm -f {remote_config} {remote_pass} "
                "/tmp/apply-libremesh-vlans.sh /tmp/picot-vlan-recovery",
            ],
            check=False,
        )
        return (
            ""
            if cleanup.returncode == 0
            else " Could not clean up temporary VLAN files; remove them after reconnecting."
        )

    print(f"Checking SSH access and board identity on {args.host}...")
    check_remote_board(args.host, device)
    try:
        ssh(args.host, f"mkdir -p {remote_dir}")
        run_command([
            *SCP_CMD,
            str(VLAN_SCRIPT), f"{args.host}:/tmp/apply-libremesh-vlans.sh",
        ])
        run_command([
            *SCP_CMD,
            str(config_path), f"{args.host}:{remote_config}",
        ])
        pass_fd, pass_name = tempfile.mkstemp(prefix="libremesh-vlan-", suffix=".pass")
        pass_bundle = Path(pass_name)
        try:
            os.fchmod(pass_fd, 0o600)
            with os.fdopen(pass_fd, "w", encoding="ascii") as output:
                output.write(f"IOT_WIFI_KEY={pass_values.get('IOT_WIFI_KEY', '')}\n")
                output.write(f"GUEST_WIFI_KEY={pass_values.get('GUEST_WIFI_KEY', '')}\n")
            run_command([
                *SCP_CMD,
                str(pass_bundle), f"{args.host}:{remote_pass}",
            ])
        finally:
            pass_bundle.unlink(missing_ok=True)
        run_command([
            *SCP_CMD,
            str(VLAN_RECOVERY_SCRIPT), f"{args.host}:/tmp/picot-vlan-recovery",
        ])
        ssh(
            args.host,
            "set -eu; "
            f"mkdir -p {remote_dir}; "
            f"chmod 600 {remote_config}; "
            f"chmod 600 {remote_pass}; "
            f"cp /tmp/apply-libremesh-vlans.sh {remote_script}; "
            f"chmod 700 {remote_script}; "
            "rm -f /tmp/apply-libremesh-vlans.sh; "
            f"{remote_script} validate {remote_config} {remote_pass}",
        )
    except DeployError as error:
        raise DeployError(f"{error}.{cleanup_remote_uploads()}") from error
    if args.validate_only:
        ssh(
            args.host,
            f"rm -f {remote_config} {remote_pass} /tmp/picot-vlan-recovery",
        )
        print("VLAN config validated; no network changes made.")
        return

    try:
        ssh(
            args.host,
            "set -eu; "
            "cp /tmp/picot-vlan-recovery /etc/init.d/picot-vlan-recovery; "
            "chmod 755 /etc/init.d/picot-vlan-recovery; "
            "rm -f /tmp/picot-vlan-recovery; "
            "/etc/init.d/picot-vlan-recovery enable",
        )
    except DeployError as error:
        raise DeployError(f"{error}.{cleanup_remote_uploads()}") from error
    print("Applying VLANs with a 180-second automatic rollback window...")
    try:
        ssh(args.host, f"{remote_script} apply {remote_config} {remote_pass}")
    except DeployError as error:
        raise DeployError(
            f"{error}. The connection may have dropped during network reload; "
            "do not retry yet. Reconnect and confirm the change, or wait for "
            f"the 180-second automatic rollback.{cleanup_remote_uploads()}"
        ) from error


def package_control_records(data: bytes) -> list[dict[str, str]]:
    text = gzip.decompress(data).decode("utf-8", errors="replace") if data.startswith(b"\x1f\x8b") else data.decode("utf-8", errors="replace")
    records: list[dict[str, str]] = []
    record: dict[str, str] = {}
    current = ""
    for line in text.splitlines() + [""]:
        if not line:
            if record:
                records.append(record)
                record = {}
                current = ""
            continue
        if line[:1].isspace() and current:
            record[current] += "\n" + line.strip()
        elif ":" in line:
            current, value = line.split(":", 1)
            record[current.strip()] = value.strip()
    return records


def collect_package_inventory(args: argparse.Namespace) -> None:
    device = resolve_device(args.device, None)
    board = check_remote_board(args.host, device)
    remote_command = r'''
set -eu
printf '__BOARD__=%s\n' "$(cat /tmp/sysinfo/board_name 2>/dev/null || printf unknown)"
for f in /etc/openwrt_release /etc/os-release; do
  [ -r "$f" ] && sed -n 's/^DISTRIB_//p; s/^OPENWRT_//p' "$f"
done
printf '__ARCH__\n'
if command -v opkg >/dev/null 2>&1; then
  opkg print-architecture 2>/dev/null
  printf '__INSTALLED__\n'
  opkg list-installed 2>/dev/null
  printf '__REPOSITORIES__\n'
  grep -hE '^src/gz[[:space:]]+' /etc/opkg/*.conf 2>/dev/null || true
else
  printf '__INSTALLED__\n'
fi
printf '__PKG_MANAGER__=%s\n' "$(command -v opkg >/dev/null 2>&1 && echo opkg || echo unknown)"
'''
    result = run_command([*SSH_CMD, args.host, remote_command], capture=True)
    inventory: dict = {
        "board": board,
        "device": device,
        "architectures": [],
        "installed": {},
        "repositories": [],
        "package_manager": "unknown",
        "release": {},
    }
    section = ""
    for line in result.stdout.splitlines():
        if line.startswith("__BOARD__="):
            inventory["board"] = line.split("=", 1)[1]
        elif line.startswith("__PKG_MANAGER__="):
            inventory["package_manager"] = line.split("=", 1)[1]
        elif line == "__ARCH__":
            section = "arch"
        elif line == "__INSTALLED__":
            section = "installed"
        elif line == "__REPOSITORIES__":
            section = "repositories"
        elif line and section == "arch":
            fields = line.split()
            if fields and fields[0] == "arch" and len(fields) >= 2:
                inventory["architectures"].append(fields[1])
            elif line:
                inventory["architectures"].append(line)
        elif line and section == "installed":
            fields = line.split(" - ", 1)
            if len(fields) == 2:
                inventory["installed"][fields[0]] = fields[1]
        elif line and section == "repositories":
            fields = line.split()
            if len(fields) >= 3 and fields[0] == "src/gz":
                inventory["repositories"].append({
                    "name": fields[1],
                    "url": fields[2],
                })
        elif "=" in line:
            key, value = line.split("=", 1)
            inventory["release"][key.strip()] = value.strip().strip("'\"")

    if inventory["package_manager"] != "opkg":
        raise DeployError("Remote package inventory requires opkg")
    if not inventory["repositories"]:
        raise DeployError("No opkg src/gz repositories found on the router")

    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote package inventory: {output}")
    print(f"Board: {inventory['board']}")
    print(f"Architectures: {' '.join(inventory['architectures']) or '(none)'}")
    print(f"Repositories: {len(inventory['repositories'])}")
    print(f"Installed packages: {len(inventory['installed'])}")


def dependency_name(raw: str) -> str | None:
    raw = raw.strip()
    raw = raw.lstrip("(").strip()
    raw = re.sub(r"^\s*[+!-]\s*", "", raw)
    if " | " in raw:
        raw = raw.split(" | ", 1)[0]
    raw = re.split(r"\s*\(", raw, maxsplit=1)[0]
    raw = raw.strip()
    return raw if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.@~-]*", raw) else None


def package_satisfies_arch(record: dict[str, str], architectures: list[str]) -> bool:
    architecture = record.get("Architecture", "")
    if not architecture:
        return True
    return architecture in {"all", "noarch", *architectures}


def download_package_bundle(args: argparse.Namespace) -> None:
    inventory_path = args.inventory.expanduser().resolve()
    if not inventory_path.is_file():
        raise DeployError(f"Package inventory not found: {inventory_path}")
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    board = inventory["board"]
    architectures = inventory["architectures"]
    installed = inventory["installed"]
    repositories = inventory["repositories"]
    if not repositories:
        raise DeployError("Inventory contains no repositories")

    records: dict[str, dict[str, str]] = {}
    repo_for_package: dict[str, str] = {}
    print("Downloading and parsing package indexes...")
    for repository in repositories:
        base = repository["url"].rstrip("/")
        index_data = None
        for suffix in ("Packages.gz", "Packages"):
            try:
                request = urllib.request.Request(
                    f"{base}/{suffix}",
                    headers={"User-Agent": USER_AGENT},
                )
                with urllib.request.urlopen(request, timeout=args.timeout) as response:
                    index_data = response.read()
                break
            except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError):
                continue
        if index_data is None:
            print(f"Warning: could not read index from {base}")
            continue
        for record in package_control_records(index_data):
            name = record.get("Package")
            if name and package_satisfies_arch(record, architectures):
                current = records.get(name)
                if current is None:
                    records[name] = record
                    repo_for_package[name] = base

    if not records:
        raise DeployError("No compatible packages found in the inventory repositories")

    requested: list[str] = []
    for package in args.package:
        requested.extend(shlex.split(package))
    if not requested:
        raise DeployError("Provide --package PACKAGE (repeatable)")

    missing = [name for name in requested if name not in records and name not in installed]
    if missing:
        raise DeployError("Requested packages not found: " + ", ".join(sorted(set(missing))))

    closure: dict[str, dict[str, str]] = {}
    pending = list(dict.fromkeys(requested))
    while pending:
        name = pending.pop(0)
        if name in installed or name in closure:
            continue
        record = records.get(name)
        if not record:
            raise DeployError(f"Dependency {name} is not in the target repositories")
        closure[name] = record
        alternatives = record.get("Depends", "")
        for raw_dep in alternatives.split(","):
            choices = [
                dependency_name(choice)
                for choice in raw_dep.split("|")
            ]
            choices = [choice for choice in choices if choice]
            selected = next(
                (
                    choice for choice in choices
                    if choice in installed or choice in records
                ),
                choices[0] if choices else None,
            )
            if selected and selected not in installed:
                pending.append(selected)

    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    package_files: list[str] = []
    for name, record in closure.items():
        filename = record.get("Filename") or record.get("Package") + "_" + record.get("Version", "") + "_*.ipk"
        if "*" in filename:
            raise DeployError(f"No exact Filename field for package {name}")
        url = urllib.parse.urljoin(repo_for_package[name].rstrip("/") + "/", filename)
        destination = output / Path(filename).name
        print(f"Downloading {name}: {url}")
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=args.timeout) as response:
                data = response.read()
        except (urllib.error.URLError, TimeoutError) as error:
            raise DeployError(f"Could not download {url}: {error}") from error
        actual_sha = hashlib.sha256(data).hexdigest()
        expected_sha = record.get("SHA256") or record.get("SHA256sum")
        if expected_sha and actual_sha != expected_sha.lower():
            raise DeployError(f"SHA256 mismatch for {name}: {destination}")
        destination.write_bytes(data)
        package_files.append(destination.name)

    manifest = {
        "board": board,
        "architectures": architectures,
        "inventory": str(inventory_path),
        "packages": sorted(closure),
        "package_files": package_files,
        "directory": str(output),
    }
    manifest_path = output / "package-bundle.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Downloaded {len(package_files)} package(s)")
    print(f"Manifest: {manifest_path}")


def push_local_packages(args: argparse.Namespace) -> None:
    device = resolve_device(args.device, None)
    check_remote_board(args.host, device)

    packages: list[Path] = []
    if getattr(args, "manifest", None):
        manifest_path = args.manifest.expanduser().resolve()
        if not manifest_path.is_file():
            raise DeployError(f"Package bundle manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_dir = manifest_path.parent
        for filename in manifest.get("package_files", []):
            package = manifest_dir / filename
            if not package.is_file():
                raise DeployError(f"Bundled package not found: {package}")
            packages.append(package)
        manifest_board = manifest.get("board")
        if manifest_board:
            remote_board = check_remote_board(args.host, device)
            if normalize_board(remote_board) != normalize_board(manifest_board):
                raise DeployError(
                    f"Manifest board {manifest_board} does not match remote {remote_board}"
                )
    for package in getattr(args, "package", []):
        package = package.expanduser().resolve()
        if not package.is_file():
            raise DeployError(f"Local package file not found: {package}")
        packages.append(package)
    for package_dir in getattr(args, "package_dir", []):
        package_dir = package_dir.expanduser().resolve()
        if not package_dir.is_dir():
            raise DeployError(f"Local package directory not found: {package_dir}")
        packages.extend(
            sorted(
                path for path in package_dir.iterdir()
                if path.is_file() and path.suffix.lower() in {".ipk", ".apk"}
            )
        )
    packages = sorted(set(packages), key=lambda path: str(path))
    if not packages:
        raise DeployError("Provide --package FILE or --package-dir DIR")

    ipk_remote: list[str] = []
    apk_remote: list[str] = []
    remote_dir = "/tmp/libremesh-offline-packages"
    ssh(args.host, f"rm -rf {remote_dir}; mkdir -p {remote_dir}")
    for package in packages:
        if package.suffix.lower() not in {".ipk", ".apk"}:
            raise DeployError(f"Unsupported package format: {package}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.@~-]*", package.name):
            raise DeployError(f"Unsafe package filename: {package.name}")
        remote = f"{remote_dir}/{package.name}"
        run_command([
            *SCP_CMD,
            str(package),
            f"{args.host}:{remote}",
        ])
        if package.suffix.lower() == ".ipk":
            ipk_remote.append(remote)
        else:
            apk_remote.append(remote)

    ipk_args = " ".join(shlex.quote(path) for path in ipk_remote)
    apk_args = " ".join(shlex.quote(path) for path in apk_remote)
    install_parts: list[str] = []
    if ipk_args:
        install_parts.append(
            f"if command -v opkg >/dev/null 2>&1; then opkg install {ipk_args}; "
            "else echo 'ERROR: .ipk packages require opkg' >&2; exit 1; fi"
        )
    if apk_args:
        install_parts.append(
            f"if command -v apk >/dev/null 2>&1; then apk add --allow-untrusted {apk_args}; "
            "else echo 'ERROR: .apk packages require apk' >&2; exit 1; fi"
        )
    install_command = "; ".join(install_parts)
    ssh(
        args.host,
        "set -eu; " + install_command
        + f"; rm -rf {remote_dir}; echo 'Local package installation complete.'",
    )
    print(f"Pushed and attempted installation of {len(packages)} local package(s).")


def autowan_online_package_command() -> str:
    return (
        "if command -v watchping >/dev/null 2>&1 && "
        "command -v flock >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1 && "
        "test -x /etc/watchping/wan-ok.d/babeld-gw && "
        "test -x /etc/watchping/wan-fail.d/babeld-gw; then "
        "echo 'Gateway health-check hooks already installed.'; "
        "elif command -v apk >/dev/null 2>&1; then "
        "apk update; apk add -- babeld-auto-gw-mode watchping flock coreutils-timeout; "
        "elif command -v opkg >/dev/null 2>&1; then "
        "opkg update; opkg install babeld-auto-gw-mode watchping flock coreutils-timeout; "
        "else echo 'ERROR: neither apk nor opkg is available' >&2; exit 1; fi; "
    )


def manage_autowan(args: argparse.Namespace) -> None:
    device = resolve_device(args.device, None)
    check_remote_board(args.host, device)
    if args.action == "status":
        ssh(
            args.host,
            "if test -x /usr/sbin/picot-autowan; then "
            "/usr/sbin/picot-autowan status; "
            "else echo 'picot-autowan: NOT INSTALLED'; "
            "echo 'network.wan.device:' \"$(uci -q get network.wan.device 2>/dev/null || echo none)\"; "
            "ip route; fi",
        )
        return
    if args.action == "disable":
        ssh(
            args.host,
            "set -eu; test -x /usr/sbin/picot-autowan; "
            "/usr/sbin/picot-autowan configure disable; "
            "/etc/init.d/picot-autowan stop; "
            "/etc/init.d/picot-autowan disable; "
            "/usr/sbin/picot-autowan demote-all",
        )
        print("Automatic WAN detection disabled; promoted ports returned to the LAN bridge.")
        return
    for path in (AUTOWAN_SCRIPT, AUTOWAN_INIT, AUTOWAN_GUARD_INIT):
        if not path.is_file():
            raise DeployError(f"Missing file: {path}")
    for path, remote in (
        (AUTOWAN_SCRIPT, "/tmp/picot-autowan"),
        (AUTOWAN_INIT, "/tmp/picot-autowan.init"),
        (AUTOWAN_GUARD_INIT, "/tmp/picot-autowan-guard.init"),
    ):
        run_command([
            *SCP_CMD,
            str(path), f"{args.host}:{remote}",
        ])
    package_commands = ""
    if args.local_packages:
        package_dir = args.local_packages.expanduser().resolve()
        if not package_dir.is_dir():
            raise DeployError(f"Local package directory not found: {package_dir}")
        packages = sorted(
            path for path in package_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".ipk", ".apk"}
        )
        if not packages:
            raise DeployError(
                f"No .ipk or .apk package files found in {package_dir}"
            )
        remote_package_dir = "/tmp/picot-autowan-packages"
        ssh(args.host, f"rm -rf {remote_package_dir}; mkdir -p {remote_package_dir}")
        ipk_remote: list[str] = []
        apk_remote: list[str] = []
        for package in packages:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.@~-]*", package.name):
                raise DeployError(f"Unsafe package filename: {package.name}")
            remote = f"{remote_package_dir}/{package.name}"
            run_command([
                *SCP_CMD,
                str(package),
                f"{args.host}:{remote}",
            ])
            if package.suffix.lower() == ".ipk":
                ipk_remote.append(remote)
            else:
                apk_remote.append(remote)
        ipk_args = " ".join(shlex.quote(path) for path in ipk_remote)
        apk_args = " ".join(shlex.quote(path) for path in apk_remote)
        package_parts: list[str] = []
        if ipk_args:
            package_parts.append(
                f"if command -v opkg >/dev/null 2>&1; then opkg install {ipk_args}; "
                "else echo 'ERROR: .ipk packages require opkg' >&2; exit 1; fi"
            )
        if apk_args:
            package_parts.append(
                f"if command -v apk >/dev/null 2>&1; then apk add --allow-untrusted {apk_args}; "
                "else echo 'ERROR: .apk packages require apk' >&2; exit 1; fi"
            )
        package_commands = "; ".join(package_parts)
        if package_commands:
            package_commands += "; "
    online_packages = (
        "echo 'Local packages staged; online package download skipped.'; "
        if args.local_packages
        else autowan_online_package_command()
    )
    cleanup_local = (
        "rm -rf /tmp/picot-autowan-packages; "
        if args.local_packages
        else ""
    )
    remote_command = "".join((
        "set -eu; ",
        "tr -d '\\015' < /tmp/picot-autowan > /usr/sbin/picot-autowan; ",
        "chmod 755 /usr/sbin/picot-autowan; ",
        "tr -d '\\015' < /tmp/picot-autowan.init > /etc/init.d/picot-autowan; ",
        "chmod 755 /etc/init.d/picot-autowan; ",
        "tr -d '\\015' < /tmp/picot-autowan-guard.init > /etc/init.d/picot-autowan-guard; ",
        "chmod 755 /etc/init.d/picot-autowan-guard; ",
        "rm -f /tmp/picot-autowan /tmp/picot-autowan.init /tmp/picot-autowan-guard.init; ",
        package_commands,
        online_packages,
        "/usr/sbin/picot-autowan check; ",
        "/usr/sbin/picot-autowan configure enable; ",
        "for p in /usr/sbin/picot-autowan /etc/init.d/picot-autowan /etc/init.d/picot-autowan-guard "
        "/etc/config/picot-autowan; do "
        "grep -qxF \"$p\" /etc/sysupgrade.conf 2>/dev/null || "
        "echo \"$p\" >> /etc/sysupgrade.conf; done; ",
        cleanup_local,
        "/etc/init.d/picot-autowan-guard enable; ",
        "/etc/init.d/picot-autowan-guard restart; ",
        "/etc/init.d/picot-autowan enable; ",
        "/etc/init.d/picot-autowan restart",
    ))
    ssh(args.host, remote_command)
    print("Automatic WAN detection is running. Check with: autowan --action status")


def finish_vlan_change(args: argparse.Namespace, action: str) -> None:
    device = resolve_device(args.device, getattr(args, "target", None))
    if not re.fullmatch(r"\d{14}-\d+", args.change_id):
        raise DeployError("Invalid VLAN change ID")
    check_remote_board(args.host, device)
    remote_script = "/root/libremesh-failsafe/apply-libremesh-vlans.sh"
    ssh(
        args.host,
        f"test -x {remote_script} && "
        f"{remote_script} {action} {shlex.quote(args.change_id)}",
    )


def stage_image(args: argparse.Namespace, image_path: Path) -> None:
    device = resolve_device(args.device, getattr(args, "target", None))
    image_path = image_path.expanduser().resolve()
    if not image_path.is_file():
        raise DeployError(f"Firmware image not found: {image_path}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", image_path.name):
        raise DeployError("Firmware image filename contains unsupported characters")
    digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
    remote_dir = "/root/libremesh-failsafe"
    remote_image = f"/tmp/{image_path.name}"
    backup_path: Path | None = None
    try:
        if getattr(args, "failsafe_dir", None):
            backup_path = create_failsafe_archive(args.failsafe_dir)
        print(f"Checking SSH access and board identity on {args.host}...")
        remote_board = check_remote_board(args.host, device)

        print("Copying firmware and rollback helper...")
        run_command([
            *SCP_CMD,
            str(image_path), f"{args.host}:{remote_image}",
        ])
        run_command([
            *SCP_CMD,
            str(ROOT / "restore-libremesh-config.sh"),
            f"{args.host}:/tmp/restore-libremesh-config.sh",
        ])
        if backup_path:
            run_command([
                *SCP_CMD,
                str(backup_path), f"{args.host}:/tmp/picot0-config.tar.gz",
            ])

        setup = (
            "set -eu; "
            f"mkdir -p {remote_dir}; "
            "tar -czf /root/libremesh-failsafe/live-config.tar.gz -C / etc/config; "
            "cp /tmp/restore-libremesh-config.sh "
            f"{remote_dir}/restore-libremesh-config.sh; "
            f"chmod 700 {remote_dir}/restore-libremesh-config.sh; "
            "rm -f /tmp/restore-libremesh-config.sh; "
            + (
                "cp /tmp/picot0-config.tar.gz "
                f"{remote_dir}/picot0-config.tar.gz; "
                f"chmod 600 {remote_dir}/picot0-config.tar.gz; "
                "rm -f /tmp/picot0-config.tar.gz; "
                if backup_path
                else ""
            )
            + f"for p in {remote_dir}/live-config.tar.gz "
            f"{remote_dir}/restore-libremesh-config.sh "
            + (
                f"{remote_dir}/picot0-config.tar.gz "
                if backup_path
                else ""
            )
            + "; do grep -qxF \"$p\" /etc/sysupgrade.conf 2>/dev/null "
            "|| echo \"$p\" >> /etc/sysupgrade.conf; done; "
            f"actual=$(sha256sum {shlex.quote(remote_image)} | awk '{{print $1}}'); "
            f"[ \"$actual\" = {shlex.quote(digest)} ] "
            "|| { echo 'Uploaded firmware checksum mismatch' >&2; exit 22; }; "
            f"sysupgrade -T {shlex.quote(remote_image)}"
        )
        ssh(args.host, setup)
        print()
        print(f"Image and rollback files are staged on {args.host}.")
        print("The current config has been backed up and added to sysupgrade.conf.")
        if backup_path:
            print(
                "The saved failsafe config is installed at "
                f"{remote_dir}/picot0-config.tar.gz."
            )
        print(f"Firmware SHA-256: {digest}")
        if args.flash:
            if not sys.stdin.isatty():
                raise DeployError("--flash requires an interactive terminal")
            confirmation = f"FLASH {remote_board}"
            print(f"This will reboot the device and install {image_path.name}.")
            print(f"Type exactly '{confirmation}' to continue:")
            if input("> ").strip() != confirmation:
                raise DeployError("Flash cancelled; staged files were left in place")
            ssh(args.host, sysupgrade_background_command(remote_image))
            print("Upgrade launch requested. Verify the reboot and inspect "
                  "/tmp/libremesh-sysupgrade.log if it does not happen.")
    finally:
        if backup_path:
            backup_path.unlink(missing_ok=True)


def add_device_option(parser: argparse.ArgumentParser, required: bool = True) -> None:
    parser.add_argument(
        "--device",
        required=required,
        metavar="DEVICE",
        help="OpenWrt board name (e.g. aruba,ap-303), Selector profile id "
        "(aruba_ap-303), or shortcut: " + ", ".join(sorted(DEVICES)),
    )


def add_failsafe_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--failsafe-dir",
        type=Path,
        help="Optional known-good backup directory containing etc/config "
        "(for example backup-PICOT0-2026-10-30); installed on the device as "
        "the 'saved' restore source",
    )


def add_package_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--extra-packages",
        action="append",
        default=[],
        metavar="LIST",
        help="Additional package names (repeatable; quote space-separated lists)",
    )
    parser.add_argument(
        "--no-default-extra-packages",
        action="store_true",
        help="Do not include packages from firmware-selector-packages.txt",
    )


def add_build_options(parser: argparse.ArgumentParser) -> None:
    add_device_option(parser, required=False)
    parser.add_argument(
        "--list-devices",
        nargs="*",
        metavar="SEARCH",
        help="List Selector device ids matching all search words (e.g. "
        "redmi ax6000; all if none given) and exit",
    )
    parser.add_argument(
        "--inject-pass",
        action="store_true",
        help="Use shared Wi-Fi, mesh, hostname and optional root-password fields "
        "from .pass with a local ImageBuilder; values are not sent to ASU",
    )
    parser.add_argument(
        "--pass-file",
        type=Path,
        default=DEFAULT_PASS_FILE,
        help="Private credential file for --inject-pass (default: .pass)",
    )
    parser.add_argument(
        "--imagebuilder-dir",
        type=Path,
        help="Use an already extracted, matching ImageBuilder instead of downloading it",
    )
    parser.add_argument(
        "--fixes-dir",
        type=Path,
        help="Use an alternate model fixes directory instead of the repository's fixes/",
    )
    parser.add_argument(
        "--target",
        help="Build target such as ipq40xx/generic; only needed if the profile "
        "exists for several targets",
    )
    parser.add_argument(
        "--version",
        default="latest",
        help="OpenWrt version, or 'latest' for the Selector's current stable release",
    )
    parser.add_argument("--feed-branch", default="master", help="LibreMesh feed branch")
    parser.add_argument(
        "--image-type",
        default="sysupgrade",
        help="Local image type to select (default sysupgrade; x86 emulator "
        "builds use 'combined')",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_FIRMWARE_OUTPUT,
        help="Directory for image and build metadata (on WSL, defaults to the Linux home directory)",
    )
    parser.add_argument(
        "--uci-defaults",
        help="Optional first-boot UCI-defaults script embedded by local ImageBuilder",
    )
    parser.add_argument(
        "--build-timeout",
        type=int,
        default=3600,
        help="Maximum local image build time in seconds",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve current Selector settings and packages without requesting a build",
    )
    add_package_options(parser)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build and optionally stage current LibreMesh Firmware Selector images."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="Build and verify a custom image")
    add_build_options(build)

    stage = commands.add_parser("stage", help="Stage an existing image and failsafes")
    add_device_option(stage)
    stage.add_argument("--host", required=True, help="SSH host, for example root@PICOT0")
    stage.add_argument("--image", required=True, type=Path)
    add_failsafe_option(stage)
    stage.add_argument(
        "--flash",
        action="store_true",
        help="Prompt for exact board confirmation and start sysupgrade",
    )

    deploy = commands.add_parser("deploy", help="Build, stage, and optionally flash")
    add_build_options(deploy)
    deploy.add_argument("--host", required=True, help="SSH host, for example root@PICOT0")
    add_failsafe_option(deploy)
    deploy.add_argument(
        "--flash",
        action="store_true",
        help="Prompt for exact board confirmation and start sysupgrade",
    )

    vlans = commands.add_parser(
        "vlans",
        help="Validate, apply or disable (--disable) an optional per-node VLAN configuration",
    )
    add_device_option(vlans)
    vlans.add_argument("--host", required=True, help="SSH host, for example root@PICOT0")
    vlans.add_argument("--config", type=Path, help="Private per-node UCI config")
    vlans.add_argument(
        "--disable",
        action="store_true",
        help="Return this node to normal behaviour without VLANs (still meshes "
        "with VLAN nodes); same timed rollback/confirm flow as enabling",
    )
    vlans.add_argument(
        "--pass-file",
        type=Path,
        default=DEFAULT_PASS_FILE,
        help="Private equipment password file (default: .pass)",
    )
    vlans.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate and stage config without changing network settings",
    )

    vlan_confirm = commands.add_parser(
        "vlan-confirm", help="Confirm a VLAN change before automatic rollback"
    )
    add_device_option(vlan_confirm)
    vlan_confirm.add_argument("--host", required=True)
    vlan_confirm.add_argument("--change-id", required=True)

    vlan_rollback = commands.add_parser(
        "vlan-rollback", help="Immediately roll back a pending VLAN change"
    )
    add_device_option(vlan_rollback)
    vlan_rollback.add_argument("--host", required=True)
    vlan_rollback.add_argument("--change-id", required=True)

    autowan = commands.add_parser(
        "autowan",
        help="Install/enable, disable or inspect automatic LAN-port WAN detection",
    )
    add_device_option(autowan)
    autowan.add_argument("--host", required=True)
    autowan.add_argument(
        "--action", choices=["enable", "disable", "status"], default="enable"
    )
    autowan.add_argument(
        "--local-packages",
        type=Path,
        metavar="DIR",
        help="Push .ipk/.apk files from this local directory and do not download packages",
    )

    push_packages = commands.add_parser(
        "push-packages",
        help="Push and install local .ipk/.apk packages over SSH without repository access",
    )
    add_device_option(push_packages)
    push_packages.add_argument("--host", required=True)
    push_packages.add_argument(
        "--package",
        action="append",
        default=[],
        type=Path,
        metavar="FILE",
        help="Local package file (repeatable)",
    )
    push_packages.add_argument(
        "--package-dir",
        action="append",
        default=[],
        type=Path,
        metavar="DIR",
        help="Directory containing local package files (repeatable)",
    )
    push_packages.add_argument(
        "--manifest",
        type=Path,
        metavar="JSON",
        help="Push all package files from a package-bundle manifest",
    )

    package_inventory = commands.add_parser(
        "package-inventory",
        help="Retrieve model, release, architecture, repositories and installed packages",
    )
    add_device_option(package_inventory)
    package_inventory.add_argument("--host", required=True)
    package_inventory.add_argument("--output", type=Path, required=True)

    package_download = commands.add_parser(
        "package-download",
        help="Download a package and transitive dependencies for an inventory",
    )
    package_download.add_argument("--inventory", type=Path, required=True)
    package_download.add_argument(
        "--package",
        action="append",
        default=[],
        metavar="NAME",
        help="Package name (repeatable)",
    )
    package_download.add_argument(
        "--output",
        type=Path,
        default=ROOT / "offline-packages",
        help="Directory for downloaded packages and bundle manifest",
    )
    package_download.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="Repository download timeout in seconds",
    )

    args = parser.parse_args()
    try:
        if (
            args.command == "deploy"
            and getattr(args, "inject_pass", False)
            and getattr(args, "flash", False)
        ):
            raise DeployError(
                "--inject-pass images require a fresh first boot, but deploy --flash "
                "preserves the current config. Build and stage the image, then install "
                "it with config reset using local recovery access."
            )
        if args.command in ("build", "deploy"):
            if args.list_devices is not None:
                list_devices(args)
                return 0
            if not args.device:
                parser.error("--device is required (use --list-devices SEARCH to find it)")
        if args.command == "build":
            build_image(args)
        elif args.command == "stage":
            stage_image(args, args.image)
        elif args.command == "deploy":
            image = build_image(args)
            if image is not None:
                stage_image(args, image)
        elif args.command == "vlans":
            configure_vlans(args)
        elif args.command == "autowan":
            manage_autowan(args)
        elif args.command == "package-inventory":
            collect_package_inventory(args)
        elif args.command == "package-download":
            download_package_bundle(args)
        elif args.command == "push-packages":
            push_local_packages(args)
        elif args.command == "vlan-confirm":
            finish_vlan_change(args, "confirm")
        else:
            finish_vlan_change(args, "rollback")
        return 0
    except (DeployError, OSError, tarfile.TarError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
