import io
import json
import sqlite3
import time
import zipfile
import unittest
from contextlib import closing
from unittest.mock import patch

from expman import common, execution_lease, lease_guard, profile_checkpoint
from expman.agent import Agent
from expman.__main__ import node_config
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

    def pinned_job(self, *, project=False, profile=False):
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
        if profile:
            spec.update(command=["python", *profile_checkpoint.HARNESS])
            spec["params"].update(arm="BX", domain="Beauty")
        if project:
            spec.update(project_bundle_id="c" * 64, experiment_id="trial")
            for node, snap in self.snaps.items():
                snap["capabilities"].extend([execution_lease.CAPABILITY, execution_lease.RESTART_CAPABILITY])
                snap["task_templates"] = [spec]
                self.sync(node, snap=snap)
        job = self.hub.submit({"spec": spec, "request_id": "pinned"})["ids"][0]
        self.sync("a", [self.report(job)], self.snaps["a"])
        return job

    def test_pinned_project_rebinds_after_lease_and_rejects_old_execution(self):
        job = self.pinned_job(project=True)
        first = self.hub.job(job)
        self.assertEqual(first["node_id"], "a")
        self.assertEqual(first["recovery"]["lease"]["seconds"], 1800)
        preview = self.hub.scheduling_preview({"spec": first["spec"]})["allocations"][0]["recovery"]
        self.assertEqual((preview["mode"], preview["backup_node_id"]), ("restart", "b"))
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        self.sync("b", snap=self.snaps["b"])
        self.assertEqual(self.hub.job(job)["generation"], 1)
        self.expire(job)
        self.hub.poll_execution_leases()
        new = self.hub.job(job)
        self.assertEqual((new["node_id"], new["generation"], new["attempt"]), ("b", 2, 2))
        self.assertEqual(new["spec"]["params"], {"expected_gpu": "GPU-b", "seed": 7})
        self.assertEqual(new["recovery"]["lease"]["seconds"], 1800)
        reply = self.sync("a", [self.report(job, seq=2, state="succeeded")], self.snaps["a"])
        self.assertIn({"id": job, "generation": 1}, reply["retired"])
        self.assertEqual(self.hub.job(job)["state"], "assigned")

    def test_pinned_project_opt_out_is_durable_and_unsafe_rebinding_is_excluded(self):
        job = self.pinned_job(project=True)
        spec = dict(self.hub.job(job)["spec"])
        spec.pop("planning")
        for plan in ({"migrate": False}, {"restart_on_loss": False}):
            self.assertIsNone(self.hub._project_fallback(dict(spec, planning=plan)))
        self.assertIsNone(self.hub._project_fallback(dict(spec, params={"expected_gpu": "GPU-other"})))
        self.hub.configure_fallback({"job_id": job, "generation": 1, "seconds": None, "project": True})
        other = self.hub.submit({"spec": spec, "request_id": "opted-out"})["ids"][0]
        self.assertIsNone(self.hub.job(other)["recovery"]["fallback_seconds"])
        self.assertIsNone(self.hub.job(other)["recovery"]["lease"])

    def test_demo_handoff_after_last_step_preserves_reported_metrics(self):
        from expman import demo_workload
        with patch.object(demo_workload, "Run") as factory, patch.object(demo_workload, "parent_alive", return_value=True):
            run = factory.return_value
            run.resuming = False
            run.output = self.root
            run.params = {"steps": 1, "delay": 0}
            run.should_stop.return_value = False
            self.assertEqual(demo_workload.main(), 0)
            final = run.metric.call_args
            run.metric.reset_mock()
            run.resuming = True
            run.checkpoint.return_value = self.root / "checkpoints" / "latest.json"
            self.assertEqual(demo_workload.main(), 0)
            run.metric.assert_called_once_with(*final.args, **final.kwargs)

    def test_native_backup_round_trip_is_bounded_and_never_used_as_a_resume_grant(self):
        job = self.pinned_job(project=True)
        record = self.hub.job(job)
        config = self.root / "node.json"
        common.atomic_json(config, node_config("a", "http://127.0.0.1:9", "test", self.root / "node", True))
        with closing(Agent(config)) as agent:
            self.check_native_backup(agent, record)
        self.expire(job)
        self.hub.poll_execution_leases()
        replacement = self.hub.job(job)
        self.assertEqual(replacement["node_id"], "b")
        self.assertIsNone(replacement["resume_checkpoint"])

    def check_native_backup(self, agent, record):
        job = record["id"]
        lane = agent.execution_transfer
        lane.native_backups = True
        db = agent.db
        db.row_factory = sqlite3.Row
        output = agent.root / "runs" / job / "work-attempt-1" / "run_output"
        output.mkdir(parents=True)
        def send(endpoint, payload):
            self.assertEqual(endpoint, "/api/execution/checkpoints")
            return self.hub.upload_execution_checkpoint("a", payload)
        with patch.object(lane, "_request", side_effect=send), patch("expman.execution_transfer.CHECKPOINT_INTERVAL_SECONDS", 0):
            for step in range(1, 4):
                (output / "latest.pt").write_bytes(bytes([step]) * 600000)
                common.atomic_json(output / "progress.json", {"epoch": step})
                lane._freeze(db, record)
                lane._upload(db, record)
                self.assertEqual(len(self.hub.job(job)["execution_checkpoints"]), min(1, step - 1))
                lane._upload(db, record)
                lane._freeze(db, record)
        copies = self.hub.job(job)["execution_checkpoints"]
        self.assertEqual(sorted(x["manifest"]["step"] for x in copies), [3])
        folder = self.hub.root / "execution-checkpoints" / job
        self.assertEqual(len(list(folder.iterdir())), 1)
        for entry in copies:
            manifest = entry["manifest"]
            self.assertTrue(manifest["backup_only"])
            with zipfile.ZipFile(folder / manifest["sha256"]) as archive:
                self.assertEqual(json.loads(archive.read("progress.json"))["epoch"], manifest["step"])
                self.assertEqual(archive.read("latest.pt"), bytes([manifest["step"]]) * 600000)

    def test_profile_backup_survives_epoch_reset_and_keeps_originals(self):
        job = self.pinned_job(project=True)
        record = self.hub.job(job)
        config = self.root / "node.json"
        common.atomic_json(config, node_config("a", "http://127.0.0.1:9", "test", self.root / "node", True))
        with closing(Agent(config)) as agent:
            lane, db = agent.execution_transfer, agent.db
            db.row_factory = sqlite3.Row
            lane.native_backups = True
            output = agent.root / "runs" / job / "work-attempt-1" / "run_output"
            with patch.object(lane, "_request", side_effect=lambda _, body: self.hub.upload_execution_checkpoint("a", body)):
                for profile, step in (("YG1", 200), ("YG2", 1)):
                    folder = output / profile
                    folder.mkdir(parents=True)
                    (folder / "latest.pt").write_bytes(profile.encode())
                    common.atomic_json(folder / "progress.json", {"epoch": step})
                    if profile == "YG1":
                        first = common.now() - 1000
                        with patch.object(common, "now", return_value=first):
                            lane._freeze(db, record)
                        lane._upload(db, record)
                        continue
                    with patch.object(common, "now", return_value=first + 899):
                        lane._freeze(db, record)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_checkpoint_outbox").fetchone()[0], 1)
                    with patch.object(common, "now", return_value=first + 900):
                        lane._freeze(db, record)
                    lane._upload(db, record)
                    self.assertEqual(self.hub.job(job)["execution_checkpoints"][0]["manifest"]["step"], 1)
                    # Stop requests bypass the cooldown. A second call after the exit
                    # must not repackage a file set that is already confirmed.
                    (folder / "latest.pt").write_bytes(b"stopping")
                    common.atomic_json(folder / "progress.json", {"epoch": 2})
                    lane._freeze(db, dict(record, stop_at=first + 901))
                    lane._upload(db, record)
                    lane._freeze(db, dict(record, state="interrupted"))
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_checkpoint_outbox").fetchone()[0], 1)
            copy, = self.hub.job(job)["execution_checkpoints"]
            with zipfile.ZipFile(self.hub.root / "execution-checkpoints" / job / copy["manifest"]["sha256"]) as archive:
                for profile in ("YG1", "YG2"):
                    self.assertEqual(archive.read(profile + "/latest.pt"), b"stopping" if profile == "YG2" else profile.encode())
            lane._clean_cache(db, job, finished=True)
            self.assertTrue((folder / "latest.pt").exists())
            self.assertFalse(list((agent.root / "execution-cache" / job).iterdir()))

    def profile_backup(self):
        job = self.pinned_job(project=True, profile=True)
        digest, bundle = "d" * 64, "c" * 64
        self.hub.db.execute("INSERT INTO projects(digest,project_id,name,size,created,bundle_id) VALUES (?,?,?,?,?,?)",
                            (digest, "profiles", "profiles", 1, time.time(), bundle))
        path = self.hub.root / "projects" / (digest + ".zip")
        path.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("project-manifest.json", json.dumps({"bundle_id": bundle,
                "harness": {"command": ["train", "{workspace}/run_output"], "resume": {"supported": False}},
                "files": {"assets/config/Beauty_seal.json": {"sha256": "a"*64}}}))
            z.writestr("assets/config/matrix.json", json.dumps({"execution_authorized": True,
                "arms": {"BX": {"seed": 42, "profiles": ["A", "B"], "domain": "Beauty", "backbone": "model"}}}))
            z.writestr("source/train.py", """latest = out / 'latest.pt'
if latest.exists():
    state = torch.load(latest, map_location='cpu')
    model.load_state_dict(state['model'])
    opt.load_state_dict(state['optimizer'])
    e.restore(state['rng'])
    best_model = state['best_model']
progress = out / 'progress.json'
""")
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as z:
            z.writestr("execution_identity.json", json.dumps({"arm":"BX","domain":"Beauty","backbone":"model",
                "seed":42,"seal":"a"*64,"gpu":"aaaabbbb-1111-2222-3333-123456789abc"}))
            z.writestr("A/latest.pt", b"opaque")
            z.writestr("A/progress.json", '{"epoch": 14}')
        data = payload.getvalue()
        self.upload(job, data, manifest=dict(self.manifest(data), path="native-backup.zip", step=14, backup_only=True))
        return job, data

    def test_profile_recovery_waits_for_capable_worker_and_downloads_before_launch(self):
        from expman.execution_transfer import prepare_adapter, adapter_folder
        job, data = self.profile_backup()
        self.assertEqual(self.hub.job(job)["recovery"]["profile_checkpoint"]["epochs"], {"A":14})
        self.hub.db.execute("UPDATE nodes SET last_seen=0 WHERE id='a'")
        self.expire(job)
        self.hub.poll_execution_leases()
        self.assertEqual(self.hub.job(job)["handoff"]["status"], "waiting_capacity")
        self.snaps["b"]["capabilities"].append(profile_checkpoint.CAPABILITY)
        task, = self.sync("b", snap=self.snaps["b"])["jobs"]
        self.assertEqual(task["spec"]["params"]["expected_gpu"], "GPU-b")
        self.assertEqual(task["resume_checkpoint"]["epochs"], {"A":14})
        self.assertEqual(task["generation"], 2)
        event, = [e for e in self.hub.job(job)["events"] if e["kind"] == "ownership_transferred"]
        self.assertFalse(event["data"]["restarted"])
        config = self.root / "node.json"
        common.atomic_json(config, node_config("b", "http://127.0.0.1:9", "test", self.root / "b", True))
        with closing(Agent(config)) as agent:
            lane = agent.execution_transfer
            self.assertIsNone(prepare_adapter(agent.root, task))
            folder = adapter_folder(agent.root, task)
            folder.mkdir(parents=True)
            (folder / "checkpoint.partial").write_bytes(data[:7])
            with patch.object(lane, "_request", side_effect=lambda _, body: self.hub.download_execution_checkpoint("b", body)):
                lane._restore(agent.db, task)
            self.assertEqual(prepare_adapter(agent.root, task), folder)
            self.assertEqual((folder / "checkpoint.zip").read_bytes(), data)
            self.assertTrue((folder / "profile_checkpoint.py").exists())
            self.assertFalse((agent.root / "runs" / job / "checkpoint.json").exists())
            agent.online = True
            env = task["spec"]["environments"][0]
            task.update(state="ready", resume_from_checkpoint=True, cached_environments=[dict(env, image_id="prepared")])
            agent._output(task).mkdir(parents=True, exist_ok=True)
            with patch("sys.platform", "linux"), patch("os.getuid", return_value=1, create=True), \
                    patch("os.getgid", return_value=1, create=True), patch.object(agent, "_verify_checkout"), \
                    patch.object(agent, "_exec") as docker:
                docker.return_value.stdout = '[{"Id":"prepared","Config":{}}]'
                agent._start(task, {"gpu_uuid": "GPU-b", "environment": env})
                create = docker.call_args_list[1].args[0]
                self.assertIn("/exlab-grants/guard.py", create)
                self.assertIn("/exlab-restore/harness.py", create)
                self.assertIn("EXPERIMENT_RESUME=1", create)
                self.assertIn("EXLAB_PROFILE_RESTORE=1", create)
                self.assertIn(f"type=bind,src={folder},dst=/exlab-restore,readonly", create)
            (folder / "checkpoint.zip").write_bytes(b"changed")
            self.assertIsNone(prepare_adapter(agent.root, task))
            lane._clean_cache(agent.db, job, finished=True)
            self.assertEqual(list(folder.iterdir()), [])

    def test_profile_recovery_manual_resume_and_invalid_metadata(self):
        job, _ = self.profile_backup()
        self.snaps["a"]["capabilities"].append(profile_checkpoint.CAPABILITY)
        self.sync("a", [self.report(job, 2, "interrupted", stopped=True)], self.snaps["a"])
        spec = self.hub.job(job)["spec"]
        wrong = {**spec, "params": {**spec["params"], "domain": "Sports"}}
        self.assertIsNone(self.hub._profile_grant(job, wrong))
        self.hub.action({"job_id": job, "action": "resume"})
        task, = self.sync("a", snap=self.snaps["a"])["jobs"]
        self.assertEqual(task["attempt"], 2)
        self.assertEqual(task["resume_checkpoint"]["source_attempt"], 1)

    def test_upgrade_adopts_previously_assigned_recovery_only_before_start(self):
        job, _ = self.profile_backup()
        self.snaps["a"]["capabilities"].append(profile_checkpoint.CAPABILITY)
        self.hub.db.execute("UPDATE jobs SET generation=2,attempt=2,state='ready',execution_state=NULL WHERE id=?", (job,))
        self.hub.db.execute("UPDATE execution_leases SET generation=2,attempt=2,granted=1 WHERE job_id=?", (job,))
        self.assertIsNone(self.sync("a", snap=self.snaps["a"])["jobs"][0]["resume_checkpoint"])
        self.hub.db.execute("UPDATE execution_leases SET granted=0 WHERE job_id=?", (job,))
        adopted = self.sync("a", snap=self.snaps["a"])["jobs"][0]["resume_checkpoint"]
        self.assertEqual(adopted["source_attempt"], 1)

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
