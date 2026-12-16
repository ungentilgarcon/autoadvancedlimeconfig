"""Compare reviewed live-node settings and packages before staged deployment."""

from __future__ import annotations

import difflib
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, replace

import fleet_file_deploy as deployment
from fleet_archive import ArchiveError, Change, Entry, MAX_ARCHIVE_BYTES, PACKAGE_NAME, read_backup

AUTOWAN = "etc/config/picot-autowan"
AUTOWAN_OPTIONS = ("probe_seconds", "down_seconds", "ping_hosts", "exclude_ports")
PROTECTED = {
    "etc/config/network", "etc/config/wireless", "etc/config/system",
    "etc/config/lime-node", "etc/config/lime-autogen", "etc/config/dropbear",
    "etc/passwd", "etc/shadow", "etc/group", "etc/hosts", "etc/sysupgrade.conf",
    "etc/hotplug.d/lime-config/picot-gateway-preference.lua",
    *deployment.PROTECTED,
}
PROTECTED_DIRS = ("etc/dropbear/", "etc/ssh/", "etc/ssl/private/", "etc/rc.d/")


@dataclass(frozen=True)
class Difference:
    node: object
    kind: str
    name: str
    before: Entry | None = None
    after: Entry | None = None


def snapshot(node) -> tuple[dict[str, Entry], set[str]]:
    argv, env = deployment.fleet.transport(node, deployment.fleet.dl.SSH_CMD)
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                [*argv, node.host, "sysupgrade -b -"], stdout=output, stderr=subprocess.PIPE,
                timeout=120, env=env, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ArchiveError(f"{node}: cannot read configuration backup: {error}") from error
        if result.returncode:
            raise ArchiveError(f"{node}: configuration backup failed")
        output.seek(0)
        files = read_backup(output.read(MAX_ARCHIVE_BYTES + 1))
    return files, installed_packages(node)


def installed_packages(node) -> set[str]:
    result = deployment.fleet.remote(
        node,
        "if command -v apk >/dev/null 2>&1; then apk info; "
        "elif command -v opkg >/dev/null 2>&1; then "
        "list=$(opkg list-installed) || exit 1; printf '%s\\n' \"$list\" | cut -d ' ' -f 1; "
        "else echo 'No supported package manager' >&2; exit 1; fi",
        timeout=120,
    )
    if result.returncode:
        raise ArchiveError(f"{node}: cannot list installed packages: {result.stderr.strip()}")
    names = result.stdout.splitlines()
    if len(names) > 10000 or any(not PACKAGE_NAME.fullmatch(name) for name in names):
        raise ArchiveError(f"{node}: invalid installed package list")
    return set(names)


def excluded(path: str) -> bool:
    return path in PROTECTED or path.startswith(PROTECTED_DIRS)


def autowan_lines(entry: Entry | None) -> tuple[list[str], dict[str, str]]:
    if entry is None:
        return ["config autowan 'settings'\n"], {}
    try:
        lines = entry.data.decode("utf-8").splitlines(keepends=True)
        parsed = [shlex.split(line, comments=True) for line in lines]
    except (UnicodeDecodeError, ValueError) as error:
        raise ArchiveError("Cannot parse Auto-WAN configuration") from error
    found = False
    active = False
    settings: dict[str, str] = {}
    for words in parsed:
        if not words:
            continue
        if words[0] == "config":
            active = words == ["config", "autowan", "settings"]
            if active and found:
                raise ArchiveError("Duplicate Auto-WAN settings section")
            found = found or active
        elif active and len(words) >= 2 and words[1] in AUTOWAN_OPTIONS:
            if len(words) != 3 or words[0] != "option" or words[1] in settings:
                raise ArchiveError(f"Invalid Auto-WAN option: {words[1]}")
            settings[words[1]] = words[2]
    if not found:
        raise ArchiveError("Auto-WAN settings section is missing")
    return lines, settings


def merge_autowan(source: Entry, target: Entry | None) -> Entry:
    _, settings = autowan_lines(source)
    lines, _ = autowan_lines(target)
    result: list[str] = []
    active = False
    for line in lines:
        words = shlex.split(line, comments=True)
        if words and words[0] == "config":
            if active:
                result.extend(f"\toption {key} {shlex.quote(settings[key])}\n"
                              for key in AUTOWAN_OPTIONS if key in settings)
            active = words == ["config", "autowan", "settings"]
        if active and len(words) >= 2 and words[0] in ("option", "list") and words[1] in AUTOWAN_OPTIONS:
            continue
        result.append(line if line.endswith("\n") else line + "\n")
    if active:
        result.extend(f"\toption {key} {shlex.quote(settings[key])}\n"
                      for key in AUTOWAN_OPTIONS if key in settings)
    return Entry("file", "".join(result).encode(), target.mode if target else 0o600)


def compare(source, targets: list, boards: dict[str, str]) -> tuple[list[Difference], list[str]]:
    source_files, source_packages = snapshot(source)
    differences: list[Difference] = []
    skipped: set[str] = set()
    for node in targets:
        target_files, target_packages = snapshot(node)
        for path, entry in sorted(source_files.items()):
            if excluded(path) or entry.kind != "file":
                skipped.add(path)
                continue
            before = target_files.get(path)
            if before is None:
                before = deployment.read_node_file(node, path)
            if before is not None and before.kind != "file":
                skipped.add(path)
                continue
            after = merge_autowan(entry, before) if path == AUTOWAN else entry
            if before != after:
                differences.append(Difference(node, "file", path, before, after))
        for name in sorted(source_packages - target_packages):
            hardware_specific = ("firmware" in name.lower() or name.startswith(("ath", "uboot", "mtd")))
            if (name == "kernel" or name.startswith("kmod-")
                    or (boards[node.name] != boards[source.name] and hardware_specific)):
                skipped.add("package:" + name)
            else:
                differences.append(Difference(node, "package", name))
        for path, entry in sorted(target_files.items()):
            if path not in source_files and not excluded(path) and entry.kind == "file":
                differences.append(Difference(node, "extra-file", path, entry, None))
        for name in sorted(target_packages - source_packages):
            differences.append(Difference(node, "extra-package", name))
    return differences, sorted(skipped)


def detail(item: Difference) -> str:
    if item.kind not in ("file", "extra-file"):
        raise ArchiveError("Only file differences have contents")
    try:
        before = (item.before.data if item.before else b"").decode("utf-8")
        after = (item.after.data if item.after else b"").decode("utf-8")
    except UnicodeDecodeError as error:
        raise ArchiveError("Binary files cannot be reviewed or synchronized") from error
    if "\x00" in before or "\x00" in after:
        raise ArchiveError("Binary files cannot be reviewed or synchronized")
    before_mode = f"{item.before.mode:04o}" if item.before else "absent"
    after_mode = f"{item.after.mode:04o}" if item.after else "absent"
    return f"Target mode: {before_mode}; source mode: {after_mode}\n" + "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="target", tofile="source", n=3,
    ))


def prepare(differences: list[Difference]) -> list:
    if not differences:
        raise ArchiveError("Select at least one difference")
    by_node: dict[str, list[Difference]] = {}
    for item in differences:
        by_node.setdefault(item.node.name, []).append(item)
    plans = []
    for items in by_node.values():
        node = items[0].node
        changes = []
        packages = []
        installed = installed_packages(node)
        for item in items:
            if item.kind not in ("file", "package"):
                raise ArchiveError("Target-only items cannot be removed")
            if item.kind == "file":
                detail(item)
                changes.append(Change(item.name, item.before, item.after))
            else:
                if item.name in installed:
                    raise ArchiveError(f"{node}: {item.name} was installed since comparison")
                packages.append(item.name)
        plan = deployment.preflight([node], changes, tuple(packages))[0]
        for planned, item in zip(plan.files, (item for item in items if item.kind == "file")):
            if planned.before != item.before or planned.after != item.after:
                raise ArchiveError(f"{node}: /{item.name} changed since comparison")
        plans.append(replace(plan, install_missing_only=True))
    return plans


def validate_applied(plan) -> None:
    if not any(item.change.path == AUTOWAN for item in plan.files):
        return
    result = deployment.fleet.remote(
        plan.node,
        "set -eu; enabled=$(uci -q get picot-autowan.settings.enabled || true); "
        "if [ \"$enabled\" = 1 ]; then "
        "test -x /etc/init.d/picot-autowan; "
        "ubus call service list '{\"name\":\"picot-autowan-guard\"}' | grep -q '\"running\": true'; "
        "armed=$(uci -q get picot-autowan.settings.guard_armed || true); "
        "complete=$(uci -q get picot-autowan.settings.guard_complete || true); "
        "test \"$armed\" != 1 || test \"$complete\" = 1; "
        "timeout 20 /etc/init.d/picot-autowan restart; fi",
        timeout=30,
    )
    if result.returncode:
        raise ArchiveError(f"{plan.node}: Auto-WAN restart failed: "
                           f"{result.stderr.strip() or 'guard or service unavailable'}")
