"""Prepare a reversible Babel default-route preference for a fleet."""

from __future__ import annotations

import json
import ipaddress
import re
import shlex
import time

import fleet_file_deploy as deployment
from fleet_archive import ArchiveError, Change, Entry

CONFIG = "etc/config/babeld"
HOOK = "etc/hotplug.d/lime-config/picot-gateway-preference.lua"


def inspect_inventory(nodes: list) -> list[dict]:
    def inspect(node):
        response = deployment.fleet.remote(node, "ubus call system board", timeout=20)
        if response.returncode:
            raise ArchiveError(f"{node}: cannot read router identity")
        try:
            board = json.loads(response.stdout)
        except (ValueError, TypeError) as error:
            raise ArchiveError(f"{node}: invalid router identity") from error
        if not isinstance(board, dict):
            raise ArchiveError(f"{node}: invalid router identity")
        return {"status": "available", "board": board.get("board_name"),
                "hostname": board.get("hostname")}

    return [inspect(node) for node in nodes]


def hook(action: str) -> bytes:
    if action != "allow" and not re.fullmatch(r"metric [1-9][0-9]{0,3}", action):
        raise ArchiveError("Invalid gateway metric")
    return f"""#!/usr/bin/lua
-- Managed by fleet gateway preference.
if os.getenv("ACTION") ~= "post" then return end
local uci = require("lime.config").get_uci_cursor()
assert(uci:get("babeld", "default4", "type") == "redistribute")
assert(uci:get("babeld", "default4", "ip") == "0.0.0.0/0")
assert(uci:get("babeld", "default6", "type") == "redistribute")
assert(uci:get("babeld", "default6", "ip") == "0::0/0")
assert(uci:set("babeld", "default4", "action", "{action}"))
assert(uci:set("babeld", "default6", "action", "{action}"))
assert(uci:commit("babeld"))
""".encode()


def update_config(contents: bytes, action: str) -> tuple[bytes, str]:
    try:
        lines = contents.decode("utf-8").splitlines(keepends=True)
        parsed = [shlex.split(line, comments=True, posix=True) for line in lines]
    except (UnicodeDecodeError, ValueError) as error:
        raise ArchiveError("Cannot parse Babel configuration") from error
    old_actions = []
    for section, prefix in (("default4", "0.0.0.0/0"), ("default6", "0::0/0")):
        sections = [i for i, words in enumerate(parsed)
                    if len(words) >= 3 and words[0] == "config" and words[2] == section]
        if len(sections) != 1 or parsed[sections[0]] != ["config", "filter", section]:
            raise ArchiveError(f"Babel must have exactly one named {section} filter")
        start = sections[0] + 1
        end = next((i for i in range(start, len(lines))
                    if parsed[i] and parsed[i][0] == "config"), len(lines))
        values: dict[str, str] = {}
        action_line = None
        for i in range(start, end):
            words = parsed[i]
            if not words:
                continue
            if len(words) != 3 or words[0] != "option" or words[1] in values:
                raise ArchiveError(f"Unexpected or duplicate {section} filter option")
            values[words[1]] = words[2]
            if words[1] == "action":
                action_line = i
        if set(values) != {"type", "ip", "le", "proto", "action"} or (
            values.get("type"), values.get("ip"), values.get("le"), values.get("proto")
        ) != ("redistribute", prefix, "0", "7") or action_line is None:
            raise ArchiveError(f"Unexpected {section} filter; refusing to alter gateway policy")
        old_actions.append(values["action"])
        lines[action_line] = f"\toption action '{action}'\n"
    if old_actions[0] != old_actions[1]:
        raise ArchiveError("IPv4 and IPv6 gateway policies differ; inspect them first")
    return "".join(lines).encode(), old_actions[0]


def prepare(nodes: list, preferred: str | None, penalty: int, inspect_inventory) -> tuple[list, dict, dict]:
    if not nodes or len({node.name for node in nodes}) != len(nodes):
        raise ArchiveError("Select distinct fleet nodes")
    if preferred is not None and preferred not in {node.name for node in nodes}:
        raise ArchiveError("The preferred gateway must be one of the selected nodes")
    if isinstance(penalty, bool) or not isinstance(penalty, int) or not 1 <= penalty <= 8192:
        raise ArchiveError("Gateway penalty must be between 1 and 8192")
    try:
        addresses = [ipaddress.ip_address(node.mesh_ip) for node in nodes]
    except (ValueError, TypeError) as error:
        raise ArchiveError("Every node needs a valid mesh IP") from error
    if len(set(addresses)) != len(addresses):
        raise ArchiveError("Every node needs a distinct mesh IP")
    details = inspect_inventory(nodes)
    if len(details) != len(nodes) or any(
        item.get("status") != "available" or not isinstance(item.get("board"), str) or not item["board"]
        or not isinstance(item.get("hostname"), str) or not item["hostname"].strip()
        for item in details
    ):
        raise ArchiveError("Every selected node must be reachable and identified")
    boards = {node.name: item["board"] for node, item in zip(nodes, details)}
    hostnames = {node.name: item["hostname"] for node, item in zip(nodes, details)}
    plans = []
    for node in nodes:
        before = deployment.read_node_file(node, CONFIG)
        old_hook = deployment.read_node_file(node, HOOK)
        if before is None:
            raise ArchiveError(f"{node}: Babel configuration is missing")
        action = "allow" if preferred is None or node.name == preferred else f"metric {penalty}"
        updated, previous = update_config(before.data, action)
        if old_hook is None:
            if previous != "allow":
                raise ArchiveError(f"{node}: existing custom gateway policy is not managed by this tool")
        elif old_hook.data != hook(previous):
            raise ArchiveError(f"{node}: existing gateway hook or policy was modified; inspect it first")
        new_hook = None if preferred is None else Entry("file", hook(action), 0o755)
        changes = [Change(CONFIG, before, Entry("file", updated, before.mode))]
        if old_hook != new_hook:
            changes.append(Change(HOOK, old_hook, new_hook))
        plan = deployment.preflight([node], changes)[0]
        if any(item.before != change.original or item.after != change.edited
               for item, change in zip(plan.files, changes)):
            raise ArchiveError(f"{node}: gateway configuration changed during the dry run")
        plans.append(plan)
    return plans, boards, hostnames


def planned_action(plan) -> str:
    entry = next((item.after for item in plan.files if item.change.path == CONFIG), None)
    if entry is None:
        raise ArchiveError(f"{plan.node}: missing planned Babel configuration")
    _, action = update_config(entry.data, "allow")
    return action


def validate_applied(plan) -> None:
    action = planned_action(plan)
    ipv4 = f"redistribute ip 0.0.0.0/0 le 0 proto 7 {action}"
    ipv6 = f"redistribute ip 0::0/0 le 0 proto 7 {action}"
    command = ("pidof babeld >/dev/null && awk -v ipv4=" + shlex.quote(ipv4)
               + " -v ipv6=" + shlex.quote(ipv6)
               + " '{$1=$1; if ($0 == ipv4) n4++; if ($0 == ipv6) n6++} "
                 "END {exit n4 == 1 && n6 == 1 ? 0 : 1}' /var/etc/babeld.conf")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if deployment.fleet.remote(plan.node, command, timeout=15).returncode == 0:
            return
        time.sleep(3)
    raise ArchiveError(f"{plan.node}: Babel did not activate the planned gateway filter")
