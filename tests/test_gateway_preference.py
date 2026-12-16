import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import fleet_file_deploy as deployment
import fleet_gateway_preference as gateway
from fleet_archive import ArchiveError, Entry


CONFIG = b"""config filter 'default4'
	option type 'redistribute'
	option ip '0.0.0.0/0'
	option le '0'
	option action 'allow'
	option proto '7'

config filter 'default6'
	option type 'redistribute'
	option ip '0::0/0'
	option le '0'
	option action 'allow'
	option proto '7'

config filter 'localdeny'
	option action 'deny'
"""


class GatewayPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.nodes = [
            deployment.fleet.Node({"name": name, "host": f"root@192.0.2.{index}",
                                   "mesh_ip": f"192.0.2.{index}"})
            for index, name in enumerate(("primary", "backup"), 1)
        ]
        self.details = [{"status": "available", "board": "test,board", "hostname": node.name}
                        for node in self.nodes]

    def prepare(self, files, preferred="primary"):
        def read(node, path):
            return files.get((node.name, path))

        with patch.object(deployment, "read_node_file", side_effect=read), \
             patch.object(deployment.fleet, "remote",
                          return_value=subprocess.CompletedProcess([], 0, "", "")):
            return gateway.prepare(self.nodes, preferred, 256, lambda nodes: self.details)[0]

    def test_preferred_gateway_has_lower_advertised_metric_and_can_be_cleared(self):
        files = {(node.name, gateway.CONFIG): Entry("file", CONFIG, 0o600) for node in self.nodes}
        plans = self.prepare(files)
        for plan, expected in zip(plans, ("allow", "metric 256")):
            config = next(item.after for item in plan.files if item.change.path == gateway.CONFIG)
            script = next(item.after for item in plan.files if item.change.path == gateway.HOOK)
            self.assertEqual(gateway.update_config(config.data, "allow")[1], expected)
            self.assertEqual(script.data, gateway.hook(expected))
            files[(plan.node.name, gateway.CONFIG)] = config
            files[(plan.node.name, gateway.HOOK)] = script
        cleared = self.prepare(files, preferred=None)
        for plan in cleared:
            self.assertIsNone(next(item.after for item in plan.files if item.change.path == gateway.HOOK))
            config = next(item.after for item in plan.files if item.change.path == gateway.CONFIG)
            self.assertEqual(gateway.update_config(config.data, "allow")[1], "allow")

    def test_refuses_unmanaged_or_ambiguous_policy(self):
        files = {(node.name, gateway.CONFIG): Entry("file", CONFIG, 0o600) for node in self.nodes}
        custom = CONFIG.replace(b"option action 'allow'", b"option action 'metric 300'")
        files[("backup", gateway.CONFIG)] = Entry("file", custom, 0o600)
        with self.assertRaisesRegex(ArchiveError, "custom gateway policy"):
            self.prepare(files)
        with self.assertRaises(ArchiveError):
            gateway.update_config(CONFIG.replace(b"option proto '7'", b"option proto '7'\n\toption if 'wan'"), "allow")
        with self.assertRaises(ArchiveError):
            gateway.update_config(CONFIG + CONFIG, "allow")
        with self.assertRaisesRegex(ArchiveError, "IPv4 and IPv6"):
            gateway.update_config(CONFIG.replace(b"option action 'allow'",
                                                 b"option action 'metric 300'", 1), "allow")

    def test_rejects_missing_preferred_gateway_and_duplicate_addresses(self):
        with self.assertRaisesRegex(ArchiveError, "preferred gateway"):
            gateway.prepare(self.nodes, "unknown", 256, lambda nodes: self.details)
        self.nodes[1].mesh_ip = self.nodes[0].mesh_ip
        with self.assertRaisesRegex(ArchiveError, "distinct mesh IP"):
            gateway.prepare(self.nodes, "primary", 256, lambda nodes: self.details)

    def test_activation_is_verified_before_confirmation_and_failure_rolls_back(self):
        files = {(node.name, gateway.CONFIG): Entry("file", CONFIG, 0o600) for node in self.nodes}
        plans = self.prepare(files)
        with patch.object(deployment.identity, "verify_nodes"), \
             patch.object(deployment, "_install"), patch.object(deployment, "_stage"), \
             patch.object(deployment, "_health", return_value=True), \
             patch.object(deployment, "_status", return_value={"state": "applied"}), \
             patch.object(deployment, "_call"), patch.object(deployment, "_recover", return_value=[]) as recover, \
             patch.object(deployment.fleet, "clock_offset", return_value=0), \
             patch.object(deployment.fleet, "remote") as remote, \
             patch.object(deployment.time, "sleep"), \
             patch.object(deployment.time, "time", return_value=0):
            with self.assertRaisesRegex(ArchiveError, "activation failed"):
                deployment.deploy(plans, "reload",
                                  validate_applied=lambda plan: (_ for _ in ()).throw(
                                      ArchiveError("activation failed")))
        recover.assert_called_once()
        remote.assert_not_called()

    def test_activation_validation_precedes_confirmation(self):
        files = {(node.name, gateway.CONFIG): Entry("file", CONFIG, 0o600) for node in self.nodes}
        plans = self.prepare(files)
        events = []

        def remote(node, command, timeout=60):
            events.append(("confirm", node.name))
            return subprocess.CompletedProcess([], 0, "", "")

        with patch.object(deployment.identity, "verify_nodes"), \
             patch.object(deployment, "_install"), patch.object(deployment, "_stage"), \
             patch.object(deployment, "_health", return_value=True), \
             patch.object(deployment, "_status", return_value={"state": "applied"}), \
             patch.object(deployment, "_call"), patch.object(deployment.fleet, "remote", side_effect=remote), \
             patch.object(deployment.fleet, "clock_offset", return_value=0), \
             patch.object(deployment.time, "sleep"), patch.object(deployment.time, "time", return_value=0):
            deployment.deploy(plans, "reload",
                              validate_applied=lambda plan: events.append(("validate", plan.node.name)))
        self.assertEqual(events, [("validate", "primary"), ("validate", "backup"),
                                  ("confirm", "primary"), ("confirm", "backup")])

    def test_running_filter_check_accepts_openwrt_whitespace(self):
        files = {(node.name, gateway.CONFIG): Entry("file", CONFIG, 0o600) for node in self.nodes}
        plan = self.prepare(files)[1]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "babeld.conf"
            config.write_text(" redistribute ip 0.0.0.0/0 le 0 proto 7  metric 256\n"
                              " redistribute ip 0::0/0 le 0 proto 7  metric 256\n")

            def remote(node, command, timeout):
                command = command.replace("/var/etc/babeld.conf", str(config))
                return subprocess.run(
                    ["sh", "-c", "pidof() { return 0; }; " + command],
                    capture_output=True, text=True, check=False,
                )

            with patch.object(deployment.fleet, "remote", side_effect=remote):
                gateway.validate_applied(plan)

    def test_cli_dry_run_does_not_deploy(self):
        args = deployment.fleet.build_parser().parse_args(
            ["gateway", "--inventory", "fleet.json", "--preferred", "primary", "--dry-run"]
        )
        with patch.object(deployment.fleet, "load_passwords"), \
             patch.object(deployment.fleet, "load_inventory", return_value=(self.nodes, {})), \
             patch.object(gateway, "prepare", return_value=([], {}, {})) as prepare, \
             patch.object(deployment, "deploy") as deploy, redirect_stdout(StringIO()):
            self.assertEqual(args.fn(args), 0)
        self.assertEqual(prepare.call_args.args[1:3], ("primary", 256))
        deploy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
