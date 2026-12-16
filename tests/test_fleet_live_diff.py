import subprocess
import unittest
from unittest.mock import patch

import fleet_file_deploy as deployment
import fleet_live_diff as live
from fleet_archive import ArchiveError, Entry


class LiveDiffTests(unittest.TestCase):
    def setUp(self):
        self.source = deployment.fleet.Node({"name": "source", "host": "root@192.0.2.1",
                                            "mesh_ip": "192.0.2.1"})
        self.target = deployment.fleet.Node({"name": "target", "host": "root@192.0.2.2",
                                            "mesh_ip": "192.0.2.2"})

    def test_autowan_copies_settings_but_preserves_target_runtime_and_enabled(self):
        source = Entry("file", b"config autowan 'settings'\n"
                       b"\toption enabled '1'\n\toption down_seconds '45'\n"
                       b"\toption promoted_port 'source-port'\n\toption guard_armed '1'\n", 0o600)
        target = Entry("file", b"config autowan 'settings'\n"
                       b"\toption enabled '0'\n\toption down_seconds '20'\n"
                       b"\toption promoted_port 'target-port'\n\toption guard_armed '1'\n", 0o600)
        merged = live.merge_autowan(source, target).data
        self.assertIn(b"option enabled '0'", merged)
        self.assertIn(b"option promoted_port 'target-port'", merged)
        self.assertIn(b"option guard_armed '1'", merged)
        self.assertIn(b"option down_seconds 45", merged)
        self.assertNotIn(b"source-port", merged)

    def test_compare_excludes_identity_and_incompatible_hardware_packages(self):
        source = {"etc/config/system": Entry("file", b"identity", 0o600),
                  "etc/config/test": Entry("file", b"source", 0o600)}
        target = {"etc/config/test": Entry("file", b"target", 0o600)}
        with patch.object(live, "snapshot", side_effect=[
            (source, {"nano", "kmod-radio", "ath10k-firmware"}),
            (target, set()),
        ]):
            items, skipped = live.compare(self.source, [self.target],
                                          {"source": "a", "target": "b"})
        self.assertEqual([(item.kind, item.name) for item in items],
                         [("file", "etc/config/test"), ("package", "nano")])
        self.assertIn("etc/config/system", skipped)
        self.assertIn("package:kmod-radio", skipped)
        self.assertIn("package:ath10k-firmware", skipped)

    def test_binary_diff_cannot_be_selected(self):
        for data in (b"\xff", b"binary\x00data"):
            item = live.Difference(self.target, "file", "etc/config/test", None,
                                   Entry("file", data, 0o600))
            with self.assertRaisesRegex(ArchiveError, "Binary"):
                live.detail(item)

    def test_target_only_items_are_not_deletable_and_modes_are_visible(self):
        entry = Entry("file", b"config\n", 0o640)
        extra = live.Difference(self.target, "extra-file", "etc/config/test", entry, None)
        self.assertIn("Target mode: 0640; source mode: absent", live.detail(extra))
        with patch.object(live, "installed_packages", return_value=set()):
            with self.assertRaisesRegex(ArchiveError, "Target-only"):
                live.prepare([extra])

    def test_preflight_refuses_stale_target_and_installed_package(self):
        item = live.Difference(self.target, "file", "etc/config/test",
                               Entry("file", b"old", 0o600), Entry("file", b"new", 0o600))
        changed = Entry("file", b"changed", 0o600)
        planned = deployment.PlannedFile(
            live.Change(item.name, item.before, item.after), changed, item.after,
        )
        with patch.object(live, "installed_packages", return_value=set()), \
             patch.object(deployment, "preflight",
                          return_value=[deployment.NodePlan(self.target, (planned,))]):
            with self.assertRaisesRegex(ArchiveError, "changed since comparison"):
                live.prepare([item])
        with patch.object(live, "installed_packages", return_value={"nano"}):
            with self.assertRaisesRegex(ArchiveError, "installed since comparison"):
                live.prepare([live.Difference(self.target, "package", "nano")])

    def test_autowan_restart_failure_aborts_validation(self):
        item = deployment.PlannedFile(live.Change(live.AUTOWAN, None, None), None, None)
        plan = deployment.NodePlan(self.target, (item,))
        with patch.object(deployment.fleet, "remote",
                          return_value=subprocess.CompletedProcess([], 1, "", "failed")):
            with self.assertRaisesRegex(ArchiveError, "Auto-WAN restart failed"):
                live.validate_applied(plan)


if __name__ == "__main__":
    unittest.main()
