"""Read-only preflight for applying reviewed archive changes to fleet nodes."""

from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import fleet_identity_approvals as identity
from fleet_archive import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    ArchiveError,
    Change,
    Entry,
    merge_change,
    packages_from_text,
    safe_path,
)

ROOT = Path(__file__).resolve().parent
HELPER = "/usr/sbin/picot-files-sync"
PROTECTED = {
    "usr/sbin/picot-files-sync",
    "usr/sbin/picot-config-sync",
    "etc/init.d/picot-config-recovery",
}
spec = importlib.util.spec_from_file_location("fleet_libremesh", ROOT / "fleet-libremesh.py")
if spec is None or spec.loader is None:
    raise ImportError("Cannot load fleet controller")
fleet = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fleet
spec.loader.exec_module(fleet)


@dataclass(frozen=True)
class PlannedFile:
    change: Change
    before: Entry | None
    after: Entry | None


@dataclass(frozen=True)
class NodePlan:
    node: object
    files: tuple[PlannedFile, ...]
    packages: tuple[str, ...] = ()
    package_manager: str | None = None
    install_missing_only: bool = False


def read_node_file(node, path: str) -> Entry | None:
    """Fetch one regular file without following symlinks or writing to the node."""
    relative = safe_path(path)
    absolute = PurePosixPath("/") / relative
    components = list(reversed(absolute.parents))[1:] + [absolute]
    checks = " ".join(
        f"if [ -L {shlex.quote(str(component))} ]; then "
        "echo 'symlink in path' >&2; exit 1; fi;"
        for component in components
    )
    quoted = shlex.quote(str(absolute))
    command = (
        f"set -eu; {checks} "
        f"if [ ! -e {quoted} ]; then echo MISSING; exit 0; fi; "
        f"if [ ! -f {quoted} ]; then echo 'not a regular file' >&2; exit 1; fi; "
        f"size=$(wc -c < {quoted}); "
        f"[ \"$size\" -le {MAX_FILE_BYTES} ] || "
        "{ echo 'file exceeds size limit' >&2; exit 1; }; "
        f"permissions=$(ls -ldn {quoted}); "
        "permissions=${permissions%% *}; "
        "printf 'FILE %s %s\\n' \"$permissions\" \"$size\"; "
        f"hexdump -v -e '1/1 \"%02x\"' {quoted}; printf '\\n'"
    )
    result = fleet.remote(node, command)
    if result.returncode:
        raise ArchiveError(f"{node}: cannot read /{relative}: {result.stderr.strip()}")
    lines = result.stdout.splitlines()
    if lines == ["MISSING"]:
        return None
    if not lines or not lines[0].startswith("FILE "):
        raise ArchiveError(f"{node}: invalid response reading /{relative}")
    try:
        _, mode, size = lines[0].split()
        size_int = int(size)
        if len(mode) != 10 or mode[0] != "-":
            raise ValueError("invalid mode")
        mode_int = 0
        for offset, (read, write, execute) in enumerate(((mode[1:4]), (mode[4:7]), (mode[7:10]))):
            if read not in "r-" or write not in "w-":
                raise ValueError("invalid mode")
            special = "sS" if offset < 2 else "tT"
            if execute not in "x-" + special:
                raise ValueError("invalid mode")
            bits = (4 if read == "r" else 0) | (2 if write == "w" else 0)
            bits |= 1 if execute in ("x", special[0]) else 0
            mode_int |= bits << (6 - 3 * offset)
            if execute in special:
                mode_int |= (0o4000, 0o2000, 0o1000)[offset]
        contents = bytes.fromhex("".join(lines[1:]))
    except ValueError as error:
        raise ArchiveError(f"{node}: invalid response reading /{relative}") from error
    if size_int < 0 or size_int > MAX_FILE_BYTES or len(contents) != size_int:
        raise ArchiveError(f"{node}: invalid file size reading /{relative}")
    if not 0 <= mode_int <= 0o7777:
        raise ArchiveError(f"{node}: invalid file mode reading /{relative}")
    return Entry("file", contents, mode_int)


def check_packages(node, packages: tuple[str, ...], expected: str | None = None) -> str:
    probe = fleet.remote(node, "if command -v apk >/dev/null; then echo apk; "
                              "elif command -v opkg >/dev/null; then echo opkg; "
                              "else echo 'neither apk nor opkg is available' >&2; exit 1; fi")
    manager = probe.stdout.strip()
    if probe.returncode:
        raise ArchiveError(f"{node}: package manager detection failed: "
                           f"{probe.stderr.strip() or 'remote command failed'}")
    if manager not in ("apk", "opkg"):
        raise ArchiveError(f"{node}: invalid package manager response")
    if expected is not None and manager != expected:
        raise ArchiveError(f"{node}: package manager changed since dry run")
    names = " ".join(shlex.quote(name) for name in packages)
    if manager == "apk":
        command = f"apk --simulate add -- {names}"
    else:
        command = (f"for pkg in {names}; do "
                   'info=$(opkg info "$pkg") || exit 1; '
                   'printf "%s\\n" "$info" | grep -Fx "Package: $pkg" >/dev/null || '
                   '{ echo "Package not found: $pkg" >&2; exit 1; }; done')
    result = fleet.remote(node, command, timeout=120)
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip() or "package check failed")[-2000:]
        raise ArchiveError(f"{node}: {manager} package preflight failed: {detail}")
    return manager


def preflight(nodes: list, changes: list[Change], packages: tuple[str, ...] = ()) -> list[NodePlan]:
    if not nodes:
        raise ArchiveError("No nodes selected")
    if not changes and not packages:
        raise ArchiveError("No changed files or packages to deploy")
    if tuple(packages_from_text(",".join(packages))) != packages:
        raise ArchiveError("Invalid package list")
    for change in changes:
        if safe_path(change.path) in PROTECTED:
            raise ArchiveError(f"Cannot replace the active recovery helper: /{change.path}")
    addresses = []
    for node in nodes:
        try:
            addresses.append(ipaddress.ip_address(node.mesh_ip))
        except ValueError as error:
            raise ArchiveError(f"{node}: a valid mesh_ip is required") from error
    if len(set(addresses)) != len(addresses):
        raise ArchiveError("Every node must have a distinct mesh_ip")
    plans = []
    for node in nodes:
        pending = fleet.remote(node, "command -v flock >/dev/null && "
                                     "test ! -s /root/libremesh-failsafe/cfg-pending")
        if pending.returncode:
            raise ArchiveError(f"{node}: flock unavailable, pending change, or SSH unavailable")
        files = []
        total = 0
        for change in changes:
            before = read_node_file(node, change.path)
            if change.original is None and before is not None:
                change = Change(change.path, before, change.edited)
                after = change.edited
            else:
                after = merge_change(change, before)
            total += (len(before.data) if before else 0) + (len(after.data) if after else 0)
            if total > MAX_TOTAL_BYTES:
                raise ArchiveError(f"{node}: merged files exceed the size limit")
            files.append(PlannedFile(change, before, after))
        manager = check_packages(node, packages) if packages else None
        plans.append(NodePlan(node, tuple(files), packages, manager))
    return plans


def fix_services(changes: list[Change]) -> list[str]:
    services = []
    for change in changes:
        parts = PurePosixPath(change.path).parts
        if len(parts) == 3 and parts[:2] == ("etc", "init.d"):
            if change.edited is None or not change.edited.mode & 0o111:
                raise ArchiveError(f"Fix service must be an executable regular file: /{change.path}")
            services.append(change.path)
    return services


def activate_fix_services(plans: list[NodePlan], services: list[str]) -> list[str]:
    completed = []
    for plan in plans:
        for path in services:
            item = next((item for item in plan.files if item.change.path == path), None)
            if item is None or item.after is None:
                raise ArchiveError(f"{plan.node}: service /{path} is missing from the deployment plan")
            service = shlex.quote("/" + safe_path(path))
            command = (
                "set -eu; command -v flock >/dev/null; "
                "exec 9>/root/libremesh-failsafe/operation.lock; flock -n 9; "
                "test ! -s /root/libremesh-failsafe/cfg-pending; "
                "test ! -L /etc; test ! -L /etc/init.d; "
                f"test ! -L {service}; test -f {service}; test -x {service}; "
                f"test \"$(sha256sum {service} | cut -d' ' -f1)\" = {_digest(item.after)}; "
                f"{service} enable 9>&-; {service} restart 9>&-"
            )
            try:
                identity.verify_nodes(fleet, [plan.node])
                _call(plan.node, command, timeout=60)
            except (ArchiveError, fleet.DeployError, OSError) as error:
                raise ArchiveError(
                    f"Files were deployed, but activation failed for {plan.node}: /{path}: {error}. "
                    f"Completed activations: {', '.join(completed) or 'none'}. "
                    "Remaining activations were not attempted; inspect services manually."
                ) from error
            completed.append(f"{plan.node}: /{path}")
    return completed


def _call(node, command: str, *, timeout: int = 60) -> str:
    result = fleet.remote(node, command, timeout=timeout)
    if result.returncode:
        raise ArchiveError(f"{node}: {result.stderr.strip() or 'remote command failed'}")
    return result.stdout


def _digest(entry: Entry | None) -> str:
    return hashlib.sha256(entry.data).hexdigest() if entry else "-"


def _mode(entry: Entry | None) -> str:
    return format(entry.mode, "o") if entry else "-"


def _manifest(plan: NodePlan) -> bytes:
    return "".join(
        f"{item.change.operation}|{item.change.path}|{_digest(item.before)}|"
        f"{_mode(item.before)}|{_digest(item.after)}|{_mode(item.after)}\n"
        for item in plan.files
    ).encode()


def _install(node, change_id: str) -> None:
    helpers = (
        (ROOT / "picot-config-sync", "/usr/sbin/picot-config-sync"),
        (ROOT / "picot-files-sync", HELPER),
        (ROOT / "picot-config-recovery", "/etc/init.d/picot-config-recovery"),
    )
    commands = []
    for local, destination in helpers:
        temporary = f"/tmp/picot-helper-{change_id}-{local.name}"
        if not fleet.push(node, local, temporary):
            raise ArchiveError(f"{node}: helper upload failed")
        commands.append(f"chmod 755 {temporary}; mv {temporary} {destination}")
    _call(node, "set -e; mkdir -p /root/libremesh-failsafe; "
          "command -v flock >/dev/null; exec 9>/root/libremesh-failsafe/operation.lock; "
          "flock -x 9; test ! -s /root/libremesh-failsafe/cfg-pending; "
          + "; ".join(commands) + "; /etc/init.d/picot-config-recovery enable")


def _stage(plan: NodePlan, change_id: str, mode: str, work: Path) -> None:
    node = plan.node
    remote_dir = f"/tmp/picot-files-{change_id}"
    _call(node, f"umask 077; mkdir -m 700 {remote_dir}")
    local_dir = work / node.name
    local_dir.mkdir(mode=0o700)
    manifest = local_dir / "manifest"
    manifest.write_bytes(_manifest(plan))
    for item in plan.files:
        if item.after:
            path = local_dir / f"data-{_digest(item.after)}"
            path.write_bytes(item.after.data)
    for path in local_dir.iterdir():
        if not fleet.push(node, path, f"{remote_dir}/{path.name}"):
            raise ArchiveError(f"{node}: staged file upload failed")
    _call(node, f"{HELPER} stage {change_id} {remote_dir} {mode}")


def _health(node, nodes: list) -> bool:
    info = fleet.node_health(node, nodes)
    return bool(info and info.get("health") == "ok"
                and info.get("peers_total") == str(len(nodes) - 1)
                and info.get("peers_ok") == info.get("peers_total"))


def install_packages(plan: NodePlan) -> None:
    manager = plan.package_manager
    if not plan.packages or manager not in ("apk", "opkg"):
        raise ArchiveError(f"{plan.node}: invalid package installation plan")
    names = " ".join(shlex.quote(name) for name in plan.packages)
    install = f"apk add -- {names}" if manager == "apk" else f"opkg install {names}"
    missing_check = ""
    if plan.install_missing_only:
        listing = ("installed=$(apk info); " if manager == "apk" else
                   "raw=$(opkg list-installed); installed=$(printf '%s\\n' \"$raw\" | cut -d ' ' -f 1); ")
        missing_check = (f"{listing}for pkg in {names}; do "
                         "if printf '%s\\n' \"$installed\" | grep -Fx \"$pkg\" >/dev/null; then "
                         "echo \"Package already installed: $pkg\" >&2; exit 1; fi; done; ")
    result = fleet.remote(plan.node, "set -e; mkdir -p /root/libremesh-failsafe; "
                          "exec 9>/root/libremesh-failsafe/operation.lock; flock -x 9; "
                          "test ! -s /root/libremesh-failsafe/cfg-pending; "
                          f"{missing_check}{install} 9>&-", timeout=600)
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip() or "remote command failed")[-2000:]
        raise ArchiveError(f"{plan.node}: {manager} installation failed: {detail}")


def _status(node, change_id: str) -> dict[str, str]:
    result = fleet.remote(node, f"{HELPER} status {change_id}")
    return fleet.kv(result.stdout) if result.returncode == 0 else {}


def _recover(nodes: list, change_id: str) -> list[str]:
    errors = []
    for node in nodes:
        status = _status(node, change_id)
        if status.get("pending") == f"files:{change_id}":
            action = "rollback"
        elif status.get("state") in ("staged", "armed"):
            action = "cancel"
        elif status.get("state") in ("rolledback", "cancelled", "missing"):
            action = None
        else:
            errors.append(f"{node}: state unknown or already confirmed")
            action = None
        if action:
            result = fleet.remote(node, f"{HELPER} {action} {change_id}", timeout=90)
            if (result.returncode and action == "cancel"
                    and _status(node, change_id).get("pending") == f"files:{change_id}"):
                action = "rollback"
                result = fleet.remote(node, f"{HELPER} rollback {change_id}", timeout=90)
            if result.returncode:
                errors.append(f"{node}: {action} failed; inspect node and watchdog")
        result = fleet.remote(node, f"rm -rf /tmp/picot-files-{change_id}")
        if result.returncode:
            errors.append(f"{node}: failed to clean temporary upload")
    return errors


def deploy(plans: list[NodePlan], mode: str, *, lead: int = 60, window: int = 600,
           validate_applied: Callable[[NodePlan], None] | None = None) -> str:
    if mode not in ("none", "reload"):
        raise ArchiveError("Invalid activation mode")
    if not 30 <= lead <= 600 or not 240 <= window <= 3600:
        raise ArchiveError("Invalid synchronization or rollback window")
    nodes = [plan.node for plan in plans]
    change_id = "web-" + uuid.uuid4().hex[:24]
    staged = []
    package_attempted = []
    package_completed = []
    try:
        identity.verify_nodes(fleet, nodes)
        for plan in plans:
            if plan.packages:
                check_packages(plan.node, plan.packages, plan.package_manager)
        for node in nodes:
            _install(node, change_id)
        unhealthy = [str(node) for node in nodes if not _health(node, nodes)]
        if unhealthy:
            raise ArchiveError("Preflight health failed: " + ", ".join(unhealthy))
        for plan in plans:
            if plan.packages:
                package_attempted.append(str(plan.node))
                install_packages(plan)
                package_completed.append(str(plan.node))
                if not all(_health(node, nodes) for node in nodes):
                    raise ArchiveError(f"Fleet health failed after package installation on {plan.node}")
        file_plans = [plan for plan in plans if plan.files]
        if not file_plans:
            return change_id
        file_nodes = [plan.node for plan in file_plans]
        file_node_names = {node.name for node in file_nodes}
        with tempfile.TemporaryDirectory(prefix="fleet-files-") as directory:
            for plan in file_plans:
                staged.append(plan.node)
                _stage(plan, change_id, mode, Path(directory))
        identity.verify_nodes(fleet, nodes)
        offsets = fleet.parallel(file_nodes, fleet.clock_offset)
        target = time.time() + lead
        for node in file_nodes:
            epoch = round(target + offsets[node.name])
            _call(node, f"{HELPER} apply-at {change_id} {epoch} {window}")
        if time.time() >= target - 15:
            raise ArchiveError("Not enough time remains to safely cancel before apply")
        time.sleep(max(0, target - time.time()) + 5)
        deadline = time.monotonic() + window - 120
        while time.monotonic() < deadline:
            checks = fleet.parallel(nodes, lambda n: (
                (n.name not in file_node_names or _status(n, change_id).get("state") == "applied")
                and _health(n, nodes)
            ))
            if all(checks.values()):
                break
            time.sleep(10)
        else:
            raise ArchiveError("Fleet did not become healthy before the rollback deadline")
        if validate_applied is not None:
            for plan in file_plans:
                for node in file_nodes:
                    _call(node, f"{HELPER} extend {change_id} 600")
                validate_applied(plan)
            if not all(fleet.parallel(nodes, lambda node: _health(node, nodes)).values()):
                raise ArchiveError("Fleet health failed after activation validation")
        for node in file_nodes:
            _call(node, f"{HELPER} extend {change_id} 600")
        failures = []
        for node in file_nodes:
            result = fleet.remote(node, f"{HELPER} confirm {change_id}")
            if result.returncode and _status(node, change_id).get("state") != "confirmed":
                failures.append(str(node))
        if failures:
            raise ArchiveError(
                "Confirmation was partial; nodes may diverge. Inspect all nodes, especially: "
                + ", ".join(failures)
            )
        return change_id
    except (ArchiveError, fleet.DeployError, OSError, subprocess.SubprocessError) as error:
        errors = _recover(staged, change_id)
        detail = f" Change ID: {change_id}."
        if package_attempted:
            detail += (" Package installation attempted on: " + ", ".join(package_attempted)
                       + "; completed on: " + (", ".join(package_completed) or "none")
                       + ". Packages and dependencies are not rolled back; a failed or timed-out "
                         "installation may be partial or still running. Inspect those nodes.")
        if errors:
            detail += " Recovery needs attention: " + "; ".join(errors)
        raise ArchiveError(str(error) + detail) from error
