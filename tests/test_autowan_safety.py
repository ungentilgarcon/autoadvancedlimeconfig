import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("sh")
SPEC = importlib.util.spec_from_file_location("autowan_deploy", ROOT / "deploy-libremesh.py")
assert SPEC and SPEC.loader
DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)


@unittest.skipUnless(SHELL, "POSIX shell required")
class AutoWanSafetyTests(unittest.TestCase):
    def run_shell(self, commands, env=None):
        source = (ROOT / "picot-autowan").read_text(encoding="utf-8")
        functions = source.rsplit('\ncase "${1:-}" in', 1)[0]
        result = subprocess.run(
            [SHELL, "-c", functions + "\n" + commands],
            env={**os.environ, **(env or {})},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def test_existing_wan_is_not_deleted_at_startup(self):
        output = self.run_shell("""
opt() { case "$1" in enabled) echo 1;; down_seconds) echo 20;; esac; }
state_get() { :; }
reconcile() { :; }
uci() {
    case "$*" in
        '-q get network.wan') return 0;;
        '-q get network.wan.proto') echo dhcp;;
        '-q get network.wan.device') echo wan;;
        *) echo "uci $*";;
    esac
}
carrier() { echo 1; }
ping() { return 0; }
wan_zone_section() { echo firewall.test; }
reload_services() { :; }
candidates() { :; }
sleep() { exit 0; }
run_daemon
""")
        self.assertNotIn("delete network.wan", output)

    def test_mesh_offer_with_different_mask_is_not_probed_as_wan(self):
        with tempfile.TemporaryDirectory() as directory:
            ipcalc = Path(directory) / "ipcalc.sh"
            ipcalc.write_text(
                '#!/bin/sh\ncase "$1/$2" in\n'
                '10.100.*.*/255.255.0.0) echo NETWORK=10.100.0.0;;\n'
                '*) exit 1;;\nesac\n',
                encoding="utf-8",
            )
            ipcalc.chmod(0o755)
            output = self.run_shell("""
RUN="$TEST_RUN"
PATH="$TEST_RUN:$PATH"
uci() {
    case "$*" in
        *network.lan.ipaddr) echo 10.100.0.1;;
        *network.lan.netmask) echo 255.255.0.0;;
        *) return 1;;
    esac
}
ip() { [ "$*" = "-o -4 addr show dev eth9" ] || echo "ip $*"; }
udhcpc() {
    printf 'ip=10.100.4.5\\nmask=255.255.255.0\\nrouter=10.100.4.1\\n' > "$LEASE_FILE"
}
ping() { echo 'unexpected public ping'; return 0; }
logger() { :; }
probe_port eth9 && exit 1
exit 0
""", {"TEST_RUN": directory})
            self.assertIn("DHCP offer is inside the mesh subnet", output)
            self.assertIn("ip link set dev eth9 master br-lan", output)
            self.assertNotIn("unexpected public ping", output)

    def test_missing_mesh_subnet_does_not_promote(self):
        with tempfile.TemporaryDirectory() as directory:
            ipcalc = Path(directory) / "ipcalc.sh"
            ipcalc.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            ipcalc.chmod(0o755)
            output = self.run_shell("""
RUN="$TEST_RUN"
PATH="$TEST_RUN:$PATH"
uci() { return 1; }
ip() { [ "$*" = "-o -4 addr show dev eth9" ] || echo "ip $*"; }
udhcpc() {
    printf 'ip=192.168.4.5\\nmask=255.255.255.0\\nrouter=192.168.4.1\\n' > "$LEASE_FILE"
}
ping() { echo 'unexpected public ping'; return 0; }
logger() { :; }
probe_port eth9 && exit 1
exit 0
""", {"TEST_RUN": directory})
            self.assertIn("cannot determine mesh subnet", output)
            self.assertIn("ip link set dev eth9 master br-lan", output)
            self.assertNotIn("unexpected public ping", output)

    def test_only_known_other_router_ipv4_addresses_are_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = Path(directory) / "hosts"
            hosts.write_text(
                "10.100.1.1 self\n"
                "10.100.2.2 peer-a\n"
                "fd00::2 peer-a\n"
                "10.100.3.3 client\n"
                "10.100.4.4 peer-b\n",
                encoding="utf-8",
            )
            output = self.run_shell(
                'mesh_peer_addresses "$TEST_HOSTS" "self peer-a peer-b" self',
                {"TEST_HOSTS": str(hosts)},
            )
            self.assertEqual(output.splitlines(), ["10.100.2.2", "10.100.4.4"])

    def test_no_reachable_peer_postpones_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "link.eth9").write_text("0\n", encoding="utf-8")
            output = self.run_shell("""
RUN="$TEST_RUN"
opt() { case "$1" in enabled) echo 1;; down_seconds) echo 20;; esac; }
state_get() { :; }
reconcile() { :; }
candidates() { echo eth9; }
carrier() { echo 1; }
uplink_free() { return 0; }
guard_ready() { return 0; }
reachable_mesh_peers() { return 1; }
probe_port() { echo "unexpected probe"; }
logger() { :; }
sleep() { exit 0; }
run_daemon
""", {"TEST_RUN": directory})
            self.assertIn("no known reachable mesh peer", output)
            self.assertNotIn("unexpected probe", output)
            self.assertEqual((Path(directory) / "link.eth9").read_text().strip(), "0")

    def test_unavailable_guard_postpones_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "link.eth9").write_text("0\n", encoding="utf-8")
            output = self.run_shell("""
RUN="$TEST_RUN"
opt() { case "$1" in enabled) echo 1;; down_seconds) echo 20;; esac; }
state_get() { :; }
reconcile() { :; }
candidates() { echo eth9; }
carrier() { echo 1; }
uplink_free() { return 0; }
guard_ready() { return 1; }
probe_port() { echo "unexpected probe"; }
logger() { :; }
sleep() { exit 0; }
run_daemon
""", {"TEST_RUN": directory})
            self.assertIn("recovery guard is unavailable", output)
            self.assertNotIn("unexpected probe", output)
            self.assertEqual((Path(directory) / "link.eth9").read_text().strip(), "0")

    def test_running_daemon_probes_already_connected_port_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "link.eth9").write_text("1\n", encoding="utf-8")
            output = self.run_shell("""
RUN="$TEST_RUN"
opt() { case "$1" in enabled) echo 1;; down_seconds) echo 20;; esac; }
state_get() { :; }
reconcile() { :; }
candidates() { echo eth9; }
carrier() { echo 1; }
uplink_free() { return 0; }
guard_ready() { return 0; }
reachable_mesh_peers() { echo 10.100.2.2; }
guard_arm() { return 0; }
guard_disarm() { return 0; }
probe_port() { echo "probed $1"; return 1; }
logger() { :; }
sleep() { [ "$1" = 2 ] || exit 0; }
run_daemon
""", {"TEST_RUN": directory})
            self.assertIn("probed eth9", output)

    def test_existing_cable_is_reconsidered_when_uplink_becomes_free(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
opt() { case "$1" in enabled) echo 1;; down_seconds) echo 20;; esac; }
state_get() { :; }
reconcile() { :; }
candidates() { echo eth9; }
carrier() { echo 1; }
FREE=0
uplink_free() { [ "$FREE" = 1 ]; }
guard_ready() { return 0; }
reachable_mesh_peers() { echo 10.100.2.2; }
guard_arm() { return 0; }
guard_disarm() { return 0; }
probe_port() { echo "probed $1"; return 1; }
logger() { :; }
sleep() {
    [ "$1" = 2 ] && return
    [ "$FREE" = 1 ] && exit 0
    FREE=1
}
run_daemon
""", {"TEST_RUN": directory})
            self.assertIn("probed eth9", output)

    def test_guard_readiness_requires_a_live_process_and_fresh_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
monotonic_seconds() { echo 100; }
echo 95 > "$RUN/guard-heartbeat"
echo $$ > "$RUN/guard-pid"
guard_ready || exit 1
echo 1 > "$RUN/guard-heartbeat"
guard_ready && exit 1
echo 95 > "$RUN/guard-heartbeat"
echo 0 > "$RUN/guard-pid"
guard_ready && exit 1
echo checked
""", {"TEST_RUN": directory})
            self.assertIn("checked", output)

    def test_guard_readiness_requires_recovery_dependencies(self):
        output = self.run_shell("""
PATH=/nonexistent
monotonic_seconds() { echo 100; }
cat() { case "$1" in */guard-heartbeat) echo 95;; */guard-pid) echo $$;; esac; }
guard_ready && exit 1
flock() { :; }
guard_ready && exit 1
timeout() { :; }
guard_ready || exit 1
echo checked
""")
        self.assertIn("checked", output)

    def test_guard_does_not_restore_over_a_changed_wan(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
state_get() {
    case "$1" in
        guard_armed|guard_had_wan|guard_wan_in_zone) echo 1;;
        guard_port|promoted_port) echo lan;;
        guard_orig_device) echo oldwan;;
    esac
}
bridge_section() { echo network.lanbridge; }
wan_zone_section() { echo firewall.wan; }
uci() {
    case "$*" in
        '-q get network.wan.device') echo anotherwan;;
        *) echo "unexpected uci $*";;
    esac
}
logger() { :; }
guard_restore && exit 1
echo refused
""", {"TEST_RUN": directory})
            self.assertIn("WAN changed since the recovery snapshot", output)
            self.assertIn("refused", output)
            self.assertNotIn("unexpected uci", output)

    def test_guard_reports_recovery_lock_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
flock() { return 1; }
logger() { :; }
guard_restore && exit 1
echo refused
""", {"TEST_RUN": directory})
            self.assertIn("ERROR: could not lock recovery", output)
            self.assertIn("refused", output)

    def test_peer_check_requires_a_successful_ping(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("shared-state", "jsonfilter"):
                executable = Path(directory) / name
                executable.write_text("#!/bin/sh\necho peer\n", encoding="utf-8")
                executable.chmod(0o755)
            output = self.run_shell("""
PATH="$TEST_RUN:$PATH"
timeout() { shift; "$@"; }
uci() { [ "$*" = "-q get system.@system[0].hostname" ] && echo self; }
mesh_peer_addresses() { echo 10.100.2.2; echo 10.100.3.3; }
ping() { [ "$5" = "$REACHABLE" ]; }
REACHABLE=10.100.3.3
reachable_mesh_peer || exit 1
REACHABLE=none
if reachable_mesh_peer; then exit 1; fi
echo checked
""", {"TEST_RUN": directory})
            self.assertIn("checked", output)

    def test_guard_waits_three_minutes_and_resets_after_recovery(self):
        output = self.run_shell("""
state_get() { case "$1" in guard_armed) echo 1;; guard_peers) echo 10.100.2.2;; esac; }
monotonic_seconds() { echo "$NOW"; }
timeout() { shift; "$@"; }
ping() { [ "$ALIVE" = 1 ]; }
guard_recover() { echo "recovery at $NOW"; }
guard_since=
NOW=10; ALIVE=0; guard_tick
NOW=189; guard_tick
NOW=190; guard_tick
NOW=200; ALIVE=1; guard_tick
NOW=201; ALIVE=0; guard_tick
NOW=380; guard_tick
NOW=381; guard_tick
""")
        self.assertEqual(output.splitlines(), ["recovery at 190", "recovery at 381"])

    def test_guard_force_recovers_without_waiting(self):
        output = self.run_shell("""
state_get() { case "$1" in guard_armed|guard_force) echo 1;; esac; }
guard_recover() { echo recovered; }
guard_tick
""")
        self.assertEqual(output.strip(), "recovered")

    def test_guard_restores_original_wan_and_bridge(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
state_get() {
    case "$1" in
        guard_armed) echo 1;; guard_port|promoted_port) echo lan;;
        guard_had_wan|guard_wan_in_zone) echo 1;; guard_orig_device) echo wan;;
    esac
}
bridge_section() { echo network.lanbridge; }
wan_zone_section() { echo firewall.wan; }
uci() {
    case "$*" in
        '-q get network.wan.device') echo lan;;
        '-q get network.lanbridge.ports') echo bat0;;
        *) echo "uci $*";;
    esac
}
reload_services() { echo reload; }
ip() { echo "ip $*"; }
state_clear() { echo clear-promoted; }
guard_disarm() { echo disarmed; }
logger() { :; }
guard_restore
""", {"TEST_RUN": directory})
            self.assertIn("uci set network.wan.device=wan", output)
            self.assertNotIn("delete network.wan", output)
            self.assertIn("uci add_list network.lanbridge.ports=lan", output)
            self.assertIn("ip link set dev lan master br-lan", output)
            self.assertIn("disarmed", output)

    def test_guard_keeps_snapshot_if_network_commit_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
state_get() {
    case "$1" in
        guard_armed) echo 1;; guard_port|promoted_port) echo lan;;
        guard_had_wan|guard_wan_in_zone) echo 0;;
    esac
}
bridge_section() { echo network.lanbridge; }
wan_zone_section() { echo firewall.wan; }
uci() {
    case "$*" in
        '-q get network.wan.device') echo lan;;
        '-q get network.wan') return 0;;
        '-q get network.lanbridge.ports') echo bat0;;
        '-q get firewall.wan.network') echo wan;;
        'commit network') return 1;;
        *) echo "uci $*";;
    esac
}
guard_disarm() { echo unexpected-disarm; }
logger() { :; }
guard_restore && exit 1
echo failed-safely
""", {"TEST_RUN": directory})
            self.assertIn("failed-safely", output)
            self.assertNotIn("unexpected-disarm", output)

    def test_interrupted_promotion_requests_guard_recovery_on_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell("""
RUN="$TEST_RUN"
opt() { echo 1; }
state_get() { [ "$1" = guard_armed ] && echo 1; }
state_set() { echo "set $*"; }
reconcile() { echo unexpected-reconcile; }
logger() { :; }
(run_daemon) && exit 1
exit 0
""", {"TEST_RUN": directory})
            self.assertIn("set guard_force 1", output)
            self.assertNotIn("unexpected-reconcile", output)

    def test_init_starts_only_when_enabled(self):
        source = (ROOT / "picot-autowan.init").read_text(encoding="utf-8")
        for enabled in ("0", "1"):
            with self.subTest(enabled=enabled):
                result = subprocess.run(
                    [SHELL, "-c", source + """
uci() { echo "$ENABLED"; }
procd_open_instance() { echo opened; }
procd_set_param() { echo "$*"; }
procd_close_instance() { echo closed; }
start_service
"""],
                    env={**os.environ, "ENABLED": enabled},
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if enabled == "1":
                    self.assertIn("command /usr/sbin/picot-autowan run", result.stdout)
                else:
                    self.assertEqual(result.stdout, "")

    def test_guard_init_starts_independently_of_autowan_setting(self):
        source = (ROOT / "picot-autowan-guard.init").read_text(encoding="utf-8")
        result = subprocess.run(
            [SHELL, "-c", source + """
uci() { exit 1; }
procd_open_instance() { :; }
procd_set_param() { echo "$*"; }
procd_close_instance() { :; }
start_service
"""], text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("command /usr/sbin/picot-autowan guard", result.stdout)


@unittest.skipUnless(SHELL, "POSIX shell required")
class AutoWanPackageTests(unittest.TestCase):
    def run_setup(self, manager, installed=False, fail=False):
        setup = """
command() {
    case "$2" in
        watchping|flock|timeout) [ "$INSTALLED" = 1 ];;
        apk|opkg) [ "$2" = "$MANAGER" ];;
        *) return 1;;
    esac
}
test() { [ "$INSTALLED" = 1 ]; }
apk() { echo "apk $*"; [ "$FAIL_INSTALL" != 1 ] || [ "$1" != add ]; }
opkg() { echo "opkg $*"; [ "$FAIL_INSTALL" != 1 ] || [ "$1" != install ]; }
set -e
"""
        return subprocess.run(
            [SHELL, "-c", setup + DEPLOY.autowan_online_package_command()],
            env={
                **os.environ,
                "MANAGER": manager,
                "INSTALLED": str(int(installed)),
                "FAIL_INSTALL": str(int(fail)),
            },
            text=True,
            capture_output=True,
            check=False,
        )

    def test_installs_with_the_available_package_manager(self):
        for manager, install in (("apk", "apk add --"), ("opkg", "opkg install")):
            with self.subTest(manager=manager):
                result = self.run_setup(manager)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"{manager} update", result.stdout)
                self.assertIn(install + " babeld-auto-gw-mode watchping flock coreutils-timeout", result.stdout)

    def test_installed_hooks_do_not_require_package_network(self):
        result = self.run_setup("none", installed=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already installed", result.stdout)

    def test_missing_manager_and_install_failures_are_reported(self):
        self.assertNotEqual(self.run_setup("none").returncode, 0)
        for manager in ("apk", "opkg"):
            with self.subTest(manager=manager):
                self.assertNotEqual(self.run_setup(manager, fail=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
