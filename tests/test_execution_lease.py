import time
import unittest
from unittest.mock import patch

from expman import common, execution_lease, lease_guard
from expman.scheduler import choose_assignment
from expman.hub import Hub
from tests import test_dynamic_compute as dynamic


class LeaseTests(unittest.TestCase):
    setUp = dynamic.DynamicComputeTests.setUp
    tearDown = dynamic.DynamicComputeTests.tearDown
    sync = dynamic.DynamicComputeTests.sync
    report = dynamic.DynamicComputeTests.report
    manifest = dynamic.DynamicComputeTests.manifest
    upload = dynamic.DynamicComputeTests.upload

    def job(self, default=False, *, resumable=True):
        env = {"profile": "gpu", "image": "example@sha256:" + "b" * 64}
        repo = "https://example.test/repo.git"
        self.snap = {**dynamic.snapshot(), "gpus": [{"uuid": "GPU-one", "profiles": ["gpu"], "total_mb": 12000}],
                     "allowed_repos": [repo], "profiles": {"gpu": env["image"]}}
        self.snap["capabilities"].append(execution_lease.CAPABILITY)
        if not resumable:
            self.snap["capabilities"].append(execution_lease.RESTART_CAPABILITY)
        spec = {"backend": "docker", "source": {"repo": repo, "commit": "a" * 40}, "command": ["python", "train.py"],
                "environments": [env], "resume_supported": resumable, "planning": {"lease_seconds": 60}}
        if default:
            del spec["planning"]
        job = self.hub.submit({"spec": spec, "request_id": "leased"})["ids"][0]
        self.assertIsNone(self.hub.job(job)["node_id"])
        self.assertFalse(self.sync("a", snap=self.snap)["jobs"][0]["lease_granted"])
        self.sync("b", snap=self.snap)
        granted = self.hub.sync("a", {"node_id": "a", "snapshot": self.snap, "reports": [self.report(job)],
                                      "lease_requests": {job: [1, 1]}})
        self.assertTrue(granted["jobs"][0]["lease_granted"])
        return job

    def expire(self, job):
        with self.hub.transaction():
            self.hub.db.execute("UPDATE execution_leases SET deadline=0 WHERE job_id=?", (job,))

    def test_default_lease_expires_after_thirty_minutes_and_transfers_checkpoint(self):
        job = self.job(default=True)
        self.upload(job)
        lease = self.hub.db.execute("SELECT seconds,deadline FROM execution_leases WHERE job_id=?", (job,)).fetchone()
        self.assertEqual(lease["seconds"], 1800)
        self.assertEqual(self.hub.job(job)["spec"]["planning"]["lease_seconds"], 1800)
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        with patch("expman.execution_control.time.monotonic", return_value=lease["deadline"] - 1):
            self.hub.poll_execution_leases()
        self.assertEqual(self.hub.job(job)["node_id"], "a")
        with patch("expman.execution_control.time.monotonic", return_value=lease["deadline"]):
            self.hub.poll_execution_leases()
        recovered = self.hub.job(job)
        self.assertEqual((recovered["node_id"], recovered["generation"]), ("b", 2))
        self.assertEqual(recovered["resume_checkpoint"], self.manifest())

    def test_default_restart_waits_for_fencing_and_for_a_capable_replacement(self):
        job = self.job(default=True, resumable=False)
        original = self.hub.job(job)
        self.assertEqual(original["spec"]["planning"], {"restart_on_loss": True, "lease_seconds": 1800})
        self.assertTrue(original["recovery"]["lease"]["granted"])
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        self.hub.poll_execution_leases()
        self.assertEqual(self.hub.job(job)["node_id"], "a")
        legacy = {**self.snap, "capabilities": [cap for cap in self.snap["capabilities"]
                                                if cap != execution_lease.RESTART_CAPABILITY]}
        self.sync("b", snap=legacy)
        self.expire(job)
        self.hub.poll_execution_leases()
        self.assertEqual(self.hub.job(job)["handoff"]["status"], "waiting_capacity")
        replacement, = self.sync("b", snap=self.snap)["jobs"]
        self.assertEqual((replacement["id"], replacement["generation"], replacement["attempt"]), (job, 2, 2))
        self.assertIsNone(replacement["resume_checkpoint"])
        restored = self.sync("a", [self.report(job, seq=2, state="succeeded")], self.snap)
        self.assertIn({"id": job, "generation": 1}, restored["retired"])
        self.assertEqual(self.hub.job(job)["node_id"], "b")

    def test_default_restart_preserves_explicit_and_embedded_hardware_binding(self):
        job = self.job(default=True, resumable=False)
        spec = self.hub.job(job)["spec"]
        spec.pop("planning")
        cases = [
            ({"mode": "manual", "node_ids": ["a"]}, {}),
            ({"mode": "auto", "gpu_uuids": ["GPU-one"]}, {}),
            ({"mode": "auto"}, {"expected_gpu": "GPU-12345678-1111-2222-3333-123456789abc"}),
        ]
        for scheduling, params in cases:
            with self.subTest(scheduling=scheduling, params=params):
                fixed = {**spec, "scheduling": scheduling, "params": params}
                preview = self.hub.scheduling_preview({"spec": fixed})
                recovery = preview["allocations"][0]["recovery"]
                self.assertEqual(recovery["mode"], "none")
                self.assertTrue(recovery["restrictions"])
        capable_nodes = self.hub._scheduling_nodes()
        legacy_nodes = [{**node, "snapshot": {**node["snapshot"],
                         "capabilities": [cap for cap in node["snapshot"]["capabilities"]
                                          if cap != execution_lease.RESTART_CAPABILITY]}} for node in capable_nodes]
        self.assertNotIn("lease_seconds", choose_assignment(spec, legacy_nodes, {})["spec"].get("planning", {}))
        shell_image = {**spec, "command": ["sh", "train.sh"]}
        self.assertNotIn("lease_seconds", choose_assignment(shell_image, capable_nodes, {})["spec"].get("planning", {}))
        turned_off = {**spec, "planning": {"restart_on_loss": False}}
        self.assertNotIn("lease_seconds", choose_assignment(turned_off, capable_nodes, {})["spec"]["planning"])

    def pinned_job(self):
        image = "example@sha256:" + "b" * 64
        repo = "https://example.test/repo.git"
        self.snaps = {}
        for node in ("a", "b"):
            snap = {**dynamic.snapshot(), "free_ram_mb": 32000, "disk_free_mb": 40000,
                    "allowed_repos": [repo], "profiles": {"gpu": image},
                    "gpus": [{"uuid": "GPU-" + node, "profiles": ["gpu"], "total_mb": 24000, "free_mb": 20000}]}
            snap["capabilities"].append("scheduler-v2")
            self.snaps[node] = snap
            self.sync(node, snap=snap)
        spec = {"backend": "docker", "source": {"repo": repo, "commit": "a" * 40},
                "command": ["python", "train.py"], "environments": [{"profile": "gpu", "image": image}],
                "resume_supported": False, "params": {"expected_gpu": "GPU-a", "seed": 7},
                "scheduling": {"mode": "manual", "node_ids": ["a"], "gpu_uuids": ["GPU-a"]}}
        job = self.hub.submit({"spec": spec, "request_id": "pinned"})["ids"][0]
        self.sync("a", [self.report(job)], self.snaps["a"])
        return job

    def test_confirmed_legacy_reboot_restarts_once_on_original_card(self):
        job = self.pinned_job()
        report = dict(self.report(job, seq=2, state="interrupted", stopped=True),
                      detail="节点重启后训练中断，算法未配置续训入口")
        for _ in range(2):
            reply = self.sync("a", [report], self.snaps["a"])
            task, = reply["jobs"]
            self.assertEqual((task["generation"], task["attempt"], task["resume_checkpoint"]), (2, 2, None))
            self.assertEqual(task["spec"]["params"]["expected_gpu"], "GPU-a")

    def test_explicit_offline_fallback_rebinds_only_device_and_retires_old_owner(self):
        job = self.pinned_job()
        self.hub.configure_fallback({"job_id": job, "generation": 1, "seconds": 1800})
        self.assertEqual(self.hub.job(job)["node_id"], "a")
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        task, = self.sync("b", snap=self.snaps["b"])["jobs"]
        self.assertEqual(task["generation"], 2)
        self.assertEqual(task["spec"]["scheduling"]["gpu_uuids"], ["GPU-b"])
        self.assertEqual(task["spec"]["params"], {"expected_gpu": "GPU-b", "seed": 7})
        reply = self.sync("a", [self.report(job, seq=2, state="succeeded")], self.snaps["a"])
        self.assertIn({"id": job, "generation": 1}, reply["retired"])
        self.assertEqual(self.hub.job(job)["state"], "assigned")

    def test_project_fallback_applies_to_future_submissions_and_respects_opt_out(self):
        job = self.pinned_job()
        spec = dict(self.hub.job(job)["spec"], project_bundle_id="a" * 64)
        import json
        self.hub.db.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), job))
        self.hub.configure_fallback({"job_id": job, "generation": 1, "seconds": 900, "project": True})
        preview = self.hub.scheduling_preview({"spec": spec})["allocations"][0]["recovery"]
        self.assertEqual(preview["fallback_seconds"], 900)
        for request, planning, expected in [("inherit", {}, 900), ("disabled", {"restart_on_loss": False}, None)]:
            new = self.hub.submit({"spec": dict(spec, planning=planning), "request_id": request})["ids"][0]
            self.assertEqual(self.hub.job(new)["recovery"]["fallback_seconds"], expected)

    def test_stop_blocks_both_offline_fallback_and_confirmed_reboot(self):
        job = self.pinned_job()
        self.hub.configure_fallback({"job_id": job, "generation": 1, "seconds": 30})
        self.hub.action({"job_id": job, "action": "stop"})
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        self.sync("b", snap=self.snaps["b"])
        report = dict(self.report(job, seq=2, state="interrupted", stopped=True), reboot_interrupted=True)
        self.sync("a", [report], self.snaps["a"])
        self.assertEqual(self.hub.job(job)["generation"], 1)

    def test_only_complete_checkpoint_moves_to_a_new_generation(self):
        job = self.job()
        self.upload(job)
        newer = {**self.manifest(b"more progress"), "step": 10}
        self.upload(job, data=b"more", manifest=newer)
        self.expire(job)
        assigned, = self.sync("b", snap=self.snap)["jobs"]
        self.assertEqual((assigned["id"], assigned["generation"], assigned["attempt"]), (job, 2, 2))
        self.assertEqual(assigned["resume_checkpoint"], self.manifest())
        reply = self.sync("a", [self.report(job, seq=2, state="succeeded")], self.snap)
        self.assertFalse(reply["jobs"])
        self.assertIn({"id": job, "generation": 1}, reply["retired"])
        self.assertEqual(self.hub.job(job)["node_id"], "b")

    def test_missing_checkpoint_waits_and_human_stop_cancels_handoff(self):
        job = self.job()
        self.expire(job)
        self.sync("b", snap=self.snap)
        self.assertEqual(self.hub.job(job)["handoff"]["status"], "waiting_checkpoint")
        self.hub.action({"job_id": job, "action": "stop"})
        self.upload(job)
        self.assertFalse(self.sync("b", snap=self.snap)["jobs"])
        self.assertEqual(self.hub.job(job)["handoff"]["status"], "canceled")

    def test_restart_waits_full_grace_and_pending_cancel_prevents_transfer(self):
        job = self.job()
        self.upload(job)
        self.expire(job)
        self.hub.close()
        self.hub = Hub(self.root / "hub")
        self.assertFalse(self.sync("b", snap=self.snap)["jobs"])
        self.assertGreater(self.hub.db.execute("SELECT deadline FROM execution_leases").fetchone()[0], time.monotonic()+60)
        self.hub.action({"job_id": job, "action": "cancel"})
        self.expire(job)
        self.sync("b", snap=self.snap)
        self.assertEqual(self.hub.job(job)["state"], "canceled")

    def test_stale_challenge_cannot_start_or_extend_training(self):
        import json
        watch, grants = self.root / "watch", self.root / "grants"
        watch.mkdir()
        grants.mkdir()
        t = [0.0]
        def advance(delay):
            t[0] += 1
            # First grant arrives in time; repeated stale grants then expire.
            if t[0] == 1:
                common.atomic_json(grants / "grant.json", (watch / "challenge").read_text())
        with patch.object(lease_guard.time, "sleep", side_effect=advance), patch.object(lease_guard.subprocess, "Popen") as spawn:
            spawn.return_value.poll.return_value = None
            self.assertEqual(lease_guard.supervise(watch, grants, 4, ["train"], lambda: t[0]), 75)
            spawn.assert_called_once_with(["train"])
            spawn.return_value.kill.assert_called_once()
        self.assertNotEqual(json.loads((grants / "grant.json").read_text()), (watch / "challenge").read_text())
        with patch.object(lease_guard.time, "sleep", side_effect=advance), patch.object(lease_guard.subprocess, "Popen") as spawn:
            lease_guard.supervise(watch, grants, 4, ["train"], lambda: t[0])
            spawn.assert_not_called()
