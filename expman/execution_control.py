"""Mutable execution state and checkpoint transport, separate from final results.

Offline takeover uses a container lease or explicit permission to retire an unleased owner.
"""
from __future__ import annotations

import base64
import binascii
import copy
import json
import os
import re
import threading
import time
import weakref
import zipfile

from . import profile_checkpoint

from .common import now, safe_child, sha256_file
from .compute_policy import number
from .scheduler import choose_assignment
from .execution_lease import CAPABILITY as LEASE_CAPABILITY, DEFAULT_SECONDS

CAPABILITY = "execution-state-v1"
CHUNK = 512 * 1024
MAX_CHECKPOINT = 64 * 1024**3


def checkpoint(value, *, allow_backup=False):
    fields = {"path", "sha256", "size", "step", "time"}
    if allow_backup and isinstance(value, dict) and value.get("backup_only") is True:
        fields.add("backup_only")
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError("Invalid execution checkpoint")
    from .result_protocol import relative
    relative(value.get("path"))
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256", ""))):
        raise ValueError("Invalid checkpoint SHA-256")
    for key, maximum in (("size", MAX_CHECKPOINT), ("step", 2**53 - 1)):
        number(value.get(key), "checkpoint." + key, maximum)
        if type(value[key]) is not int:
            raise ValueError("Checkpoint size/step must be integers")
    number(value.get("time"), "checkpoint.time")
    return copy.deepcopy(value)


def validate_state(value, attempt, generation):
    fields = {"schema_version", "generation", "attempt", "ever_started", "stopped_confirmed",
              "checkpoint", "progress", "release", "resources", "diagnostics"}
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError("Invalid execution state fields")
    if (type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or type(value.get("generation")) is not int or value["generation"] != generation
            or type(value.get("attempt")) is not int or value["attempt"] != attempt):
        raise ValueError("Execution state identity mismatch")
    for key in ("ever_started", "stopped_confirmed"):
        if type(value.get(key)) is not bool:
            raise ValueError(key + " must be boolean")
    if value.get("checkpoint") is not None:
        checkpoint(value["checkpoint"])
    for key in ("progress", "resources", "diagnostics"):
        if key in value and not isinstance(value[key], dict):
            raise ValueError(key + " must be an object")
    release = value.get("release")
    if release is not None and (not isinstance(release, str) or len(release) > 300):
        raise ValueError("Invalid resource release reason")
    if len(json.dumps(value, allow_nan=False).encode("utf-8")) > 128 * 1024:
        raise ValueError("Execution state exceeds 128 KiB; transfer checkpoint bytes separately")
    return copy.deepcopy(value)


def initialize(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
    for name, declaration in (("generation", "INTEGER NOT NULL DEFAULT 1"), ("execution_state", "TEXT"),
                              ("resume_checkpoint", "TEXT")):
        if name not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN " + name + " " + declaration)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS execution_owners (
            job_id TEXT NOT NULL REFERENCES jobs(id), generation INTEGER NOT NULL, node_id TEXT NOT NULL,
            first_attempt INTEGER NOT NULL, last_attempt INTEGER,
            PRIMARY KEY(job_id,generation));
        CREATE TABLE IF NOT EXISTS execution_handoffs (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), generation INTEGER NOT NULL,
            target_node_id TEXT, reason TEXT NOT NULL, status TEXT NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS project_fallbacks (
            bundle TEXT PRIMARY KEY, seconds INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS execution_fallbacks (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE, seconds INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS execution_queue_controls (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), priority INTEGER NOT NULL,
            hold INTEGER NOT NULL, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS execution_leases (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), generation INTEGER NOT NULL, attempt INTEGER NOT NULL,
            seconds INTEGER NOT NULL, epoch TEXT NOT NULL, deadline REAL NOT NULL,
            granted INTEGER NOT NULL DEFAULT 0, expired INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS execution_leases_pending ON execution_leases(deadline)
            WHERE expired=0;
        CREATE TABLE IF NOT EXISTS execution_checkpoint_gc (
            job_id TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(job_id,sha256));
        CREATE TABLE IF NOT EXISTS execution_checkpoint_uploads (
            job_id TEXT NOT NULL REFERENCES jobs(id), attempt INTEGER NOT NULL, generation INTEGER NOT NULL,
            sha256 TEXT NOT NULL, manifest TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
            received REAL, PRIMARY KEY(job_id,attempt,sha256));
    """)
    db.execute("INSERT OR IGNORE INTO execution_owners SELECT id,generation,node_id,1,NULL FROM jobs WHERE node_id IS NOT NULL")


REBOOT = "节点重启，已确认停止"


def restartable(spec):
    planning = spec.get("planning", {})
    command = spec.get("command") or [""]
    return (spec.get("backend") == "docker" and spec.get("resume_supported") is False
            and spec.get("result_delivery", {}).get("mode") == "lightweight"
            and planning.get("restart_on_loss") is not False and planning.get("migrate") is not False
            and bool(re.fullmatch(r"python(?:3(?:[.]\d+)?)?", command[0].rsplit("/", 1)[-1])))


def portable_restart(spec):
    if not restartable(spec):
        return None
    task = copy.deepcopy(spec)
    pins = task.get("scheduling", {}).get("gpu_uuids", [])
    expected = task.get("params", {}).pop("expected_gpu", None)
    if expected is not None and pins != [expected]:
        return None
    task["scheduling"] = {"mode": "auto", "node_ids": [], "preferred_node_ids": [], "gpu_uuids": []}
    if re.search("GPU-[0-9a-f]{8}-", json.dumps([task["command"], task.get("params")]), re.I):
        return None
    return task


def alternate_assignment(spec, nodes, counts):
    from .scheduler import select_device
    task = portable_restart(spec)
    if task is None:
        return None
    choices = []
    for node in nodes:
        assignment = choose_assignment(task, [node], counts)
        if not assignment:
            continue
        bound = assignment["spec"]
        device = select_device(bound, node["snapshot"], [])
        if not device:
            continue
        gpu = device["gpu_uuid"]
        bound["scheduling"].update(mode="manual", node_ids=[node["id"]], gpu_uuids=[gpu])
        if "expected_gpu" in spec.get("params", {}):
            bound["params"]["expected_gpu"] = gpu
        choices.append((counts.get(node["id"], 0), node["id"], assignment))
    return min(choices)[2] if choices else None


class ExecutionControlHubMixin:
    def _recover_reboot(self, row):
        spec = json.loads(row["spec"])
        if (spec.get("result_delivery", {}).get("mode") != "lightweight" or self._project_is_deleted(spec)
                or spec.get("planning", {}).get("migrate") is False
                or not (restartable(spec) or spec.get("resume_supported") is True)):
            return
        self._queue_handoff(row, reason=REBOOT)

    def _fallback(self, job_id):
        row = self.db.execute("SELECT seconds FROM execution_fallbacks WHERE job_id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def _project_fallback(self, spec):
        if not spec.get("project_bundle_id"):
            return None
        row = self.db.execute("SELECT seconds FROM project_fallbacks WHERE bundle=?",
                              (spec.get("project_bundle_id"),)).fetchone()
        if row is not None:
            # A saved zero is a durable project opt-out, distinct from no preference.
            return row[0] or None
        scheduling = spec.get("scheduling", {})
        nodes = scheduling.get("node_ids", [])
        cards = scheduling.get("gpu_uuids", [])
        # A single initial device is common in imported harnesses. Keep explicit
        # multi-device allowlists intact and only relax a portable job on failure.
        if len(nodes) > 1 or len(cards) > 1 or not (nodes or cards):
            return None
        if portable_restart(spec) is not None:
            return spec.get("planning", {}).get("lease_seconds", DEFAULT_SECONDS)
        return None

    def _inherit_fallback(self, job_id, spec):
        seconds = self._project_fallback(spec)
        if seconds and portable_restart(spec) is not None:
            self.db.execute("INSERT INTO execution_fallbacks VALUES (?,?)", (job_id, seconds))

    def _protect_assignment(self, seconds, assignment, nodes):
        from . import execution_lease
        spec = assignment["spec"]
        if spec.get("planning", {}).get("lease_seconds") or not seconds:
            return
        owner = next(node for node in nodes if node["id"] == assignment["node_id"])
        caps = owner["snapshot"].get("capabilities", [])
        if LEASE_CAPABILITY in caps and execution_lease.RESTART_CAPABILITY in caps and restartable(spec):
            spec["planning"] = dict(spec.get("planning", {}), restart_on_loss=True,
                                    lease_seconds=execution_lease.DEFAULT_SECONDS)

    def configure_fallback(self, payload):
        from .hub import APIError, _integer
        if (not isinstance(payload, dict) or set(payload) - {"job_id", "generation", "seconds", "project"}
                or not {"job_id", "generation", "seconds"} <= payload.keys() or type(payload.get("project", False)) is not bool):
            raise ValueError("Invalid recovery settings")
        seconds = payload["seconds"]
        if seconds is not None:
            seconds = _integer(seconds, "seconds", 30, 86400)
        with self.transaction():
            row = self._find_job(payload["job_id"])
            if row["generation"] != payload["generation"]:
                raise APIError(409, "执行代次已改变，请刷新")
            if seconds is None:
                self.db.execute("DELETE FROM execution_fallbacks WHERE job_id=?", (row["id"],))
            else:
                if portable_restart(json.loads(row["spec"])) is None:
                    raise APIError(409, "此任务无法自动改绑显卡")
                self.db.execute("INSERT OR REPLACE INTO execution_fallbacks VALUES (?,?)", (row["id"], seconds))
            if payload.get("project"):
                bundle = json.loads(row["spec"]).get("project_bundle_id")
                if not bundle:
                    raise ValueError("任务没有关联项目版本")
                self.db.execute("INSERT OR REPLACE INTO project_fallbacks VALUES (?,?)", (bundle, seconds or 0))
            self._event(row["id"], "recovery_configured", {"seconds": seconds, "project": payload.get("project", False)})
            self._assign()
            return {"seconds": seconds}

    def _offline_fallbacks(self):
        # A live lease always takes precedence. Legacy tasks can only be reassigned
        # without a stop acknowledgement after explicit permission for this job.
        return self.db.execute("""
            SELECT j.id FROM execution_fallbacks f JOIN jobs j ON j.id=f.job_id
            JOIN nodes n ON n.id=j.node_id
            LEFT JOIN execution_handoffs h ON h.job_id=j.id AND h.generation=j.generation
            WHERE n.last_seen+f.seconds<=? AND j.state IN ('assigned','preparing','ready','running','stopping')
            AND (COALESCE(j.action,'') NOT IN ('stop','cancel') OR
                 (j.action='stop' AND h.status='requested' AND h.target_node_id IS NULL AND h.reason!='手动交接'))
            AND NOT EXISTS (SELECT 1 FROM execution_leases l WHERE l.job_id=j.id AND l.generation=j.generation)
            AND json_extract(n.snapshot,'$.capabilities') LIKE '%execution-state-v1%'
        """, (now(),)).fetchall()

    def _arm_lease(self, job_id, generation, attempt, seconds):
        # The guard starts its clock before asking for renewal. The Center
        # grants an extra margin for guard scheduling and container teardown.
        self.db.execute("INSERT INTO execution_leases(job_id,generation,attempt,seconds,epoch,deadline) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(job_id) DO UPDATE SET generation=excluded.generation,attempt=excluded.attempt,"
                        "seconds=excluded.seconds,epoch=excluded.epoch,deadline=excluded.deadline,granted=0,expired=0",
                        (job_id, generation, attempt, seconds, self.lease_epoch, time.monotonic() + seconds + 15))

    def _expire_leases(self):
        tick = time.monotonic()
        # A restarted or promoted Center waits a full interval before fencing
        # a grant made by its predecessor, irrespective of wall clock skew.
        self.db.execute("UPDATE execution_leases SET epoch=?,deadline=?+seconds+15 WHERE epoch!=? AND expired=0",
                        (self.lease_epoch, tick, self.lease_epoch))
        due = self.db.execute("SELECT * FROM execution_leases WHERE expired=0 AND deadline<=?", (tick,)).fetchall()
        for lease in due:
            row = self._find_job(lease["job_id"])
            self.db.execute("UPDATE execution_leases SET expired=1 WHERE job_id=?", (row["id"],))
            if row["generation"] != lease["generation"] or max(1, row["attempt"]) != lease["attempt"]:
                continue
            if row["state"] in ("canceled", "succeeded", "failed", "paused"):
                continue
            handoff = self.db.execute("SELECT 1 FROM execution_handoffs WHERE job_id=? AND generation=? "
                                      "AND status IN ('requested','waiting_checkpoint','waiting_capacity')",
                                      (row["id"], row["generation"])).fetchone()
            if not handoff and row["action"] in ("stop", "cancel"):
                self.db.execute("UPDATE jobs SET state=?,attempt=?,updated=?,detail=?,runtime=NULL WHERE id=?",
                                ("canceled" if row["action"] == "cancel" else "interrupted", lease["attempt"],
                                 now(), "执行租约到期，保留已下达的停止指令", row["id"]))
                continue
            self.db.execute("UPDATE jobs SET state='interrupted',attempt=?,updated=?,detail=?,runtime=NULL WHERE id=?",
                            (lease["attempt"], now(), "执行租约到期，等待接管", row["id"]))
            if not handoff:
                self.db.execute("INSERT OR REPLACE INTO execution_handoffs VALUES (?,?,NULL,?,'requested',?)",
                                (row["id"], row["generation"], "执行租约到期", now()))
            self._event(row["id"], "lease_expired", {"generation": row["generation"], "attempt": lease["attempt"]})

    def _renew_lease(self, row, seconds, requested):
        attempt = max(1, row["attempt"])
        if row["state"] in ("paused", "canceled", "failed", "interrupted", "succeeded") or row["action"] in ("stop", "cancel"):
            return False
        lease = self.db.execute("SELECT * FROM execution_leases WHERE job_id=?", (row["id"],)).fetchone()
        if not lease or (lease["generation"], lease["attempt"]) != (row["generation"], attempt):
            self._arm_lease(row["id"], row["generation"], attempt, seconds)
        elif lease["expired"]:
            return False
        grant = requested == [row["generation"], attempt]
        self.db.execute("UPDATE execution_leases SET deadline=?, granted=MAX(granted,?) WHERE job_id=?",
                        (time.monotonic() + seconds + 15, int(grant), row["id"]))
        return grant

    def _record_execution_owner(self, job_id, node_id, generation=1, first_attempt=1):
        self.db.execute("INSERT OR IGNORE INTO execution_owners VALUES (?,?,?,?,NULL)",
                        (job_id, generation, node_id, first_attempt))
        seconds = self.db.execute("SELECT json_extract(spec,'$.planning.lease_seconds') FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        if seconds:
            self._arm_lease(job_id, generation, first_attempt, seconds)

    def _execution_result_owner(self, node_id, job_id, attempt):
        from .hub import APIError
        row = self._find_job(job_id)
        history = self.db.execute("SELECT 1 FROM execution_owners WHERE job_id=? AND node_id=? AND first_attempt<=? "
                                  "AND (last_attempt IS NULL OR last_attempt>=?)", (job_id, node_id, attempt, attempt)).fetchone()
        if not history and not (row["generation"] == 1 and row["node_id"] == node_id):
            raise APIError(403, "Result/evidence does not belong to this node's execution attempts")
        return row

    def _archive_owner(self, job_id, node_id):
        from .hub import APIError
        row = self._find_job(job_id)
        if row["node_id"] != node_id and not self.db.execute("SELECT 1 FROM execution_owners WHERE job_id=? AND node_id=?", (job_id, node_id)).fetchone():
            raise APIError(403, "Archive does not belong to this node")
        return row

    def _execution_fence(self, row, node_id, generation):
        from .hub import APIError
        if type(generation) is not int or generation < 1:
            raise ValueError("Invalid execution generation")
        if row["node_id"] == node_id and row["generation"] == generation:
            return True
        old = self.db.execute("SELECT 1 FROM execution_owners WHERE job_id=? AND node_id=? AND generation=? AND last_attempt IS NOT NULL",
                              (row["id"], node_id, generation)).fetchone()
        if old:
            return False
        raise APIError(403, "Execution generation does not belong to this node")

    def _execution_public(self, job, *, full=False, prefetched=None):
        value = job.get("execution_state")
        if isinstance(value, str):
            value = json.loads(value)
        if value and not full:
            value = {key: item for key, item in value.items() if key not in ("diagnostics", "resources")}
        job["execution_state"] = value
        pending = (prefetched[0].get(job["id"]) if prefetched is not None else
                   self.db.execute("SELECT * FROM execution_handoffs WHERE job_id=?", (job["id"],)).fetchone())
        job["handoff"] = dict(pending) if pending else None
        control = (prefetched[1].get(job["id"]) if prefetched is not None else
                   self.db.execute("SELECT priority,hold,revision FROM execution_queue_controls WHERE job_id=?", (job["id"],)).fetchone())
        job["queue_control"] = {**{key: control[key] for key in ("priority", "hold", "revision")}, "hold": bool(control["hold"])} if control else {"priority": job["spec"].get("priority", 0), "hold": False, "revision": 0}
        return job

    def set_queue_control(self, payload):
        from .hub import APIError, _integer
        if not isinstance(payload, dict) or set(payload) != {"job_id", "priority", "hold", "revision"}:
            raise ValueError("Queue control requires job_id, priority, hold and revision")
        priority = _integer(payload["priority"], "priority", -100, 100)
        revision = _integer(payload["revision"], "revision")
        if type(payload["hold"]) is not bool:
            raise ValueError("hold must be boolean")
        with self.transaction():
            row = self._find_job(payload["job_id"])
            old = self.db.execute("SELECT * FROM execution_queue_controls WHERE job_id=?", (row["id"],)).fetchone()
            if old and old["priority"] == priority and bool(old["hold"]) == payload["hold"] and revision in (old["revision"], old["revision"] - 1):
                return {**dict(old), "hold": bool(old["hold"])}
            if row["node_id"] is not None or row["state"] != "queued":
                raise APIError(409, "任务已被节点领取；请使用停止或交接操作")
            if revision != (old["revision"] if old else 0):
                raise APIError(409, "排队策略已变化，请刷新后重试")
            self.db.execute("INSERT OR REPLACE INTO execution_queue_controls VALUES (?,?,?,?)", (row["id"], priority, int(payload["hold"]), revision + 1))
            self._event(row["id"], "queue_control", {"priority": priority, "hold": payload["hold"]})
            self._assign()
            return {"job_id": row["id"], "priority": priority, "hold": payload["hold"], "revision": revision + 1}

    def _queue_handoff(self, row, target=None, reason="手动交接"):
        spec = json.loads(row["spec"])
        if spec.get("result_delivery", {}).get("mode") != "lightweight":
            return False  # Legacy archives keep their original ownership contract.
        if spec.get("planning", {}).get("migrate", True) is False:
            return False
        node = self.db.execute("SELECT snapshot FROM nodes WHERE id=?", (row["node_id"],)).fetchone()
        if node is None or CAPABILITY not in json.loads(node[0]).get("capabilities", []):
            return False
        old = self.db.execute("SELECT * FROM execution_handoffs WHERE job_id=?", (row["id"],)).fetchone()
        if old and old["generation"] == row["generation"] and old["status"] in ("requested", "waiting_checkpoint", "waiting_capacity"):
            return True
        self.db.execute("INSERT OR REPLACE INTO execution_handoffs VALUES (?,?,?,?,?,?)",
                        (row["id"], row["generation"], target, reason, "requested", now()))
        if row["state"] not in ("paused", "interrupted", "failed"):
            self.db.execute("UPDATE jobs SET action='stop',command_id=command_id+1,updated=? WHERE id=?", (now(), row["id"]))
        self._event(row["id"], "handoff_requested", {"target_node_id": target, "reason": reason, "generation": row["generation"]})
        return True

    def request_handoff(self, payload):
        from .hub import APIError
        if not isinstance(payload, dict) or set(payload) - {"job_id", "generation", "target_node_id"}:
            raise ValueError("Invalid handoff request")
        with self.transaction():
            row = self._find_job(payload.get("job_id"))
            if type(payload.get("generation")) is not int or payload["generation"] != row["generation"]:
                raise APIError(409, "实验归属已变化，请刷新后重试")
            if row["node_id"] is None or row["state"] in ("succeeded", "canceled"):
                raise APIError(409, "此实验当前不能交接")
            target = payload.get("target_node_id")
            if target is not None and (not isinstance(target, str) or target == row["node_id"] or
                    not self.db.execute("SELECT 1 FROM nodes WHERE id=?", (target,)).fetchone()):
                raise ValueError("Select a different, registered target node")
            if not self._queue_handoff(row, target):
                raise APIError(409, "交接需要新版 Worker、轻量结果协议和允许迁移的实验")
            self._assign()
            return dict(self.db.execute("SELECT * FROM execution_handoffs WHERE job_id=?", (row["id"],)).fetchone())

    def _policy_handoffs(self, node_id, snapshot):
        availability = snapshot.get("availability", {})
        # Stop-and-hold preserves local ownership. Only release hands work off.
        stopping = availability.get("mode") == "release"
        for row in self.db.execute("SELECT id,state,action,command_ack,command_id,generation,execution_state FROM job_summaries "
                                   "WHERE node_id=? AND state NOT IN ('succeeded','canceled','failed')", (node_id,)).fetchall():
            state = json.loads(row["execution_state"]) if row["execution_state"] else {}
            handoff = self.db.execute("SELECT generation,status FROM execution_handoffs WHERE job_id=?", (row["id"],)).fetchone()
            if (row["action"] == "resume" and row["command_ack"] < row["command_id"]) or (
                    row["action"] == "stop" and handoff and handoff["generation"] == row["generation"]
                    and handoff["status"] == "canceled"):
                continue  # A manual stop cancels automatic recovery until explicitly resumed/handed off.
            # A previously manually paused task must never become an automatic resume.
            if row["state"] not in ("succeeded", "canceled", "failed") and (state.get("release") or
                    (stopping and row["state"] not in ("paused", "interrupted"))):
                self._queue_handoff(self._find_job(row["id"]), reason=state.get("release") or availability.get("reason", "释放资源"))

    def _profile_grant(self, job_id, spec):
        """Only Center can turn an authenticated, completed backup into a restore grant."""
        if not profile_checkpoint.eligible(spec):
            return None
        saved = self.db.execute(
            "SELECT attempt,manifest FROM execution_checkpoint_uploads WHERE job_id=? AND complete=1 "
            "AND json_extract(manifest,'$.backup_only')=1 ORDER BY generation DESC,attempt DESC,received DESC LIMIT 1",
            (job_id,)).fetchone()
        if not saved:
            return None
        bundle = spec["project_bundle_id"]
        params = spec["params"]
        cache = self.__dict__.setdefault("_profile_contracts", {})
        key = (bundle, params["arm"], params["domain"], params.get("chosen"))
        try:
            if key not in cache:
                project = self.db.execute("SELECT digest FROM projects WHERE bundle_id=? AND deleted_at IS NULL LIMIT 1",
                                          (bundle,)).fetchone()
                if not project:
                    return None
                path = safe_child(self.root, "projects/" + project[0] + ".zip")
                cache[key] = profile_checkpoint.project_contract(path, spec)
            contract = cache[key]
            if not contract:
                return None
            value = json.loads(saved["manifest"])
            path = safe_child(self.root, f"execution-checkpoints/{job_id}/{value['sha256']}")
            if path.stat().st_size != value["size"]:
                return None
            with zipfile.ZipFile(path) as archive:
                identity, epochs = profile_checkpoint.inspect_snapshot(archive, contract)
            return dict(value, adapter=profile_checkpoint.CAPABILITY, contract=contract,
                        source_attempt=saved["attempt"], source_gpu=identity["gpu"], epochs=epochs)
        except (KeyError, TypeError, ValueError, OSError, AttributeError, RuntimeError, zipfile.BadZipFile):
            return None

    def _adopt_queued_checkpoint(self, row, spec, capabilities):
        # A pre-upgrade failover may still be waiting in the destination queue.
        # Attach a snapshot only before the new owner has started or received a lease.
        if (row["generation"] <= 1 or row["resume_checkpoint"] or row["state"] not in ("assigned", "preparing", "ready")
                or profile_checkpoint.CAPABILITY not in capabilities or row["action"] in ("cancel", "stop")
                or (row["execution_state"] and json.loads(row["execution_state"]).get("ever_started"))
                or not self.db.execute("SELECT 1 FROM execution_leases WHERE job_id=? AND generation=? "
                                       "AND granted=0 AND expired=0", (row["id"], row["generation"])).fetchone()):
            return None
        grant = self._profile_grant(row["id"], spec)
        if grant and grant["source_attempt"] < row["attempt"]:
            self.db.execute("UPDATE jobs SET resume_checkpoint=?,detail=? WHERE id=?",
                            (json.dumps(grant), "已为待启动的接管任务匹配原生断点", row["id"]))
            self._event(row["id"], "profile_checkpoint_assigned", {"attempt": row["attempt"], "checkpoint": grant})
            return grant
        return None

    def _maintain_handoffs(self, nodes, counts, offline=()):
        pending = self.db.execute("SELECT h.*,j.state AS job_state FROM execution_handoffs h JOIN jobs j ON j.id=h.job_id "
                                  "WHERE h.status IN ('requested','waiting_checkpoint','waiting_capacity')").fetchall()
        for handoff in pending:
            row = self._find_job(handoff["job_id"])
            state = json.loads(row["execution_state"]) if row["execution_state"] else {}
            if row["state"] in ("succeeded", "canceled"):
                self.db.execute("UPDATE execution_handoffs SET status='finished',updated=? WHERE job_id=?", (now(), row["id"]))
                continue
            fence = self.db.execute("SELECT granted FROM execution_leases WHERE job_id=? AND generation=? AND attempt=? AND expired=1",
                                    (row["id"], row["generation"], row["attempt"])).fetchone()
            if row["state"] not in ("paused", "interrupted", "failed") or not (state.get("stopped_confirmed") or fence):
                continue
            spec, resume = json.loads(row["spec"]), None
            reboot = handoff["reason"] == REBOOT
            fallback = self._fallback(row["id"])
            if (reboot or fallback) and self._project_is_deleted(spec):
                continue
            restarts = bool((fence and spec.get("planning", {}).get("restart_on_loss"))
                            or ((reboot or fallback) and restartable(spec) and row["state"] != "failed"))
            adapted = self._profile_grant(row["id"], spec)
            if adapted:
                resume = adapted
            elif (fence or reboot) and not restarts:
                saved = self.db.execute("SELECT manifest FROM execution_checkpoint_uploads WHERE job_id=? AND generation<=? "
                                        "AND attempt<=? AND complete=1 AND json_extract(manifest,'$.backup_only') IS NULL "
                                        "ORDER BY generation DESC,attempt DESC,"
                                        "json_extract(manifest,'$.step') DESC,received DESC LIMIT 1",
                                        (row["id"], row["generation"], row["attempt"])).fetchone()
                manifest = saved[0] if saved else row["resume_checkpoint"]
                if not manifest and (reboot or fence["granted"]):
                    self.db.execute("UPDATE execution_handoffs SET status='waiting_checkpoint',updated=? WHERE job_id=? AND status!='waiting_checkpoint'", (now(), row["id"]))
                    continue
                resume = json.loads(manifest) if manifest else None
            elif not restarts and state.get("ever_started"):
                manifest = state.get("checkpoint")
                if not manifest or (spec.get("resume_supported") is not True and spec["backend"] != "demo"):
                    self.db.execute("UPDATE execution_handoffs SET status='waiting_checkpoint',updated=? WHERE job_id=? AND status!='waiting_checkpoint'", (now(), row["id"]))
                    continue
                received = self.db.execute("SELECT manifest FROM execution_checkpoint_uploads WHERE job_id=? AND attempt=? AND generation=? AND sha256=? AND complete=1",
                    (row["id"], row["attempt"], row["generation"], manifest["sha256"])).fetchone()
                if not received:
                    self.db.execute("UPDATE execution_handoffs SET status='waiting_checkpoint',updated=? WHERE job_id=? AND status!='waiting_checkpoint'", (now(), row["id"]))
                    continue
                resume = json.loads(received[0])
            if callable(nodes):
                nodes = nodes()
            destinations = [n for n in nodes if CAPABILITY in n["snapshot"].get("capabilities", [])]
            if adapted:
                destinations = [n for n in destinations if profile_checkpoint.CAPABILITY in n["snapshot"].get("capabilities", [])]
            if handoff["target_node_id"]:
                destinations = [n for n in destinations if n["id"] == handoff["target_node_id"]]
            elif handoff["reason"] == "手动交接":
                destinations = [n for n in destinations if n["id"] != row["node_id"]]
            if adapted and fallback and handoff["target_node_id"] and handoff["target_node_id"] != row["node_id"]:
                assignment = alternate_assignment(spec, destinations, counts)
            elif fallback and (restarts or adapted) and not handoff["target_node_id"]:
                others = [n for n in destinations if n["id"] != row["node_id"]]
                original = choose_assignment(spec, destinations, counts)
                assignment = original if reboot and original else alternate_assignment(spec, others, counts) or original
            elif fence and not handoff["target_node_id"]:
                alternatives = [n for n in destinations if n["id"] != row["node_id"]]
                assignment = choose_assignment(spec, alternatives, counts)
                if assignment is None:
                    # A recovered original node can take a new, fenced generation.
                    assignment = choose_assignment(spec, destinations, counts)
            else:
                assignment = choose_assignment(spec, destinations, counts)
            if not assignment:
                self.db.execute("UPDATE execution_handoffs SET status='waiting_capacity',updated=? WHERE job_id=? AND status!='waiting_capacity'", (now(), row["id"]))
                continue
            detail = "执行租约到期，正在交接至 " if fence else "已确认原进程停止，正在交接至 "
            self._transfer(row, assignment, resume, restarts and not adapted, detail, nodes, counts)
        for item in offline:
            row = self._find_job(item["id"])
            spec = json.loads(row["spec"])
            if spec.get("planning", {}).get("lease_seconds") or self._project_is_deleted(spec):
                continue
            if callable(nodes):
                nodes = nodes()
            others = [n for n in nodes if n["id"] != row["node_id"]
                      and CAPABILITY in n["snapshot"].get("capabilities", [])]
            adapted = self._profile_grant(row["id"], spec)
            if adapted:
                others = [n for n in others if profile_checkpoint.CAPABILITY in n["snapshot"].get("capabilities", [])]
            assignment = alternate_assignment(spec, others, counts)
            if assignment:
                self.db.execute("INSERT OR REPLACE INTO execution_handoffs VALUES (?,?,NULL,?,'requested',?)",
                                (row["id"], row["generation"], "失联超时，允许换卡重跑", now()))
                self._transfer(row, assignment, adapted, not adapted, "原节点失联，已撤销旧代次，正在交接至 ", nodes, counts)

    def _transfer(self, row, assignment, resume, restarts, detail, nodes, counts):
        self._protect_assignment(self._fallback(row["id"]), assignment, nodes)
        target, generation, attempt = assignment["node_id"], row["generation"] + 1, max(1, row["attempt"]) + 1
        self.db.execute("UPDATE execution_owners SET last_attempt=? WHERE job_id=? AND generation=?", (max(1, row["attempt"]), row["id"], row["generation"]))
        self.db.execute("UPDATE jobs SET node_id=?,spec=?,state='assigned',generation=?,attempt=?,seq=0,execution_state=NULL,"
                        "resume_checkpoint=?,action=NULL,command_ack=command_id,resume_after_attempt=NULL,updated=?,detail=? WHERE id=?",
                        (target, json.dumps(assignment["spec"]), generation, attempt, json.dumps(resume) if resume else None,
                         now(), detail + target, row["id"]))
        if restarts:
            self.db.execute("UPDATE jobs SET timing=NULL,runtime=NULL,metrics='{}',log_tail='' WHERE id=?", (row["id"],))
        self._record_execution_owner(row["id"], target, generation, attempt)
        self.db.execute("UPDATE execution_handoffs SET status='assigned',updated=? WHERE job_id=?", (now(), row["id"]))
        self._event(row["id"], "ownership_transferred", {"from": row["node_id"], "to": target,
            "generation": generation, "attempt": attempt, "checkpoint": resume, "restarted": bool(restarts)})
        counts[target] = counts.get(target, 0) + 1
        from .scheduler import duration_estimate
        for node in nodes:
            if node["id"] == target:
                node["queued_work_seconds"] = node.get("queued_work_seconds", 0) + duration_estimate(assignment["spec"], node)

    def _prune_checkpoints(self, job_id):
        """Retire receipts transactionally. Never drop an unfinished recovery."""
        job = self.db.execute("SELECT state,resume_checkpoint FROM jobs WHERE id=?", (job_id,)).fetchone()
        finished = job["state"] in ("succeeded", "canceled")
        restoring = (json.loads(job["resume_checkpoint"])["sha256"] if job["resume_checkpoint"]
                     and job["state"] in ("assigned", "preparing", "ready", "starting") else None)
        rows = self.db.execute(
            "SELECT attempt,sha256,complete,manifest,generation FROM execution_checkpoint_uploads WHERE job_id=? "
            "ORDER BY generation DESC,attempt DESC,CASE WHEN json_extract(manifest,'$.backup_only')=1 "
            "THEN json_extract(manifest,'$.time') ELSE json_extract(manifest,'$.step') END DESC,received DESC,rowid DESC",
            (job_id,)).fetchall()
        kept = set()
        verified = max(((r["generation"], r["attempt"]) for r in rows if r["complete"]), default=(0, 0))
        for row in rows:
            digest = row["sha256"]
            if not finished:
                if not row["complete"] and (row["generation"], row["attempt"]) >= verified:
                    continue
                # A raw backup cannot supersede a usable resume checkpoint.
                kind = json.loads(row["manifest"]).get("backup_only", False)
                if row["complete"] and (kind not in kept or digest == restoring):
                    kept.add(kind)
                    continue
            self.db.execute("INSERT OR IGNORE INTO execution_checkpoint_gc VALUES (?,?)", (job_id, digest))
            self.db.execute("DELETE FROM execution_checkpoint_uploads WHERE job_id=? AND attempt=? AND sha256=?",
                            (job_id, row["attempt"], digest))

    def _reclaim_checkpoint_files(self):
        from .project_cleanup import owned_path
        with self.lock:
            pending = self.db.execute("SELECT job_id,sha256 FROM execution_checkpoint_gc").fetchall()
        for job_id, digest in pending:
            if not re.fullmatch(r"[0-9a-f]{32}", job_id) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            key = f"execution-checkpoints/{job_id}/{digest}"
            with self.lock:
                if self.updating or self.center_state["mode"] != "primary":
                    return
                if key in self.center_file_manifest or any(
                        guard.locked() and job == job_id and sha == digest
                        for (job, _, sha), guard in getattr(self, "execution_upload_locks", {}).items()):
                    continue
                if not self.db.execute("SELECT 1 FROM execution_checkpoint_uploads WHERE job_id=? AND sha256=?",
                                       (job_id, digest)).fetchone():
                    try:
                        for suffix in ("", ".partial"):
                            owned_path(self.root, key + suffix).unlink(missing_ok=True)
                    except (OSError, ValueError):
                        continue  # Keep the tombstone for retry, including after restart.
                self.db.execute("DELETE FROM execution_checkpoint_gc WHERE job_id=? AND sha256=?", (job_id, digest))

    def reclaim_checkpoints(self):
        with self.lock:
            if self.updating or self.center_state["mode"] != "primary":
                return
            candidates = self.db.execute(
                "SELECT c.job_id FROM execution_checkpoint_uploads c JOIN jobs j ON c.job_id=j.id "
                "GROUP BY c.job_id HAVING j.state IN ('succeeded','canceled') OR COUNT(*)>1").fetchall()
            if candidates:
                with self.transaction():
                    for (job_id,) in candidates:
                        self._prune_checkpoints(job_id)
        self._reclaim_checkpoint_files()

    def _confirm_checkpoint(self, key, manifest):
        job_id, attempt, digest = key
        with self.transaction():
            self.db.execute("UPDATE execution_checkpoint_uploads SET complete=1,received=? "
                            "WHERE job_id=? AND attempt=? AND sha256=?", (now(), *key))
            self._event(job_id, "checkpoint_received", {"attempt": attempt, "sha256": digest, "size": manifest["size"]})
            self._prune_checkpoints(job_id)
            if not manifest.get("backup_only"):
                self._assign()
        self._reclaim_checkpoint_files()
        return {"offset": manifest["size"], "complete": True, "manifest": manifest}

    def upload_execution_checkpoint(self, node_id, payload):
        from .hub import APIError, _integer
        if not isinstance(payload, dict) or set(payload) != {"job_id", "attempt", "generation", "manifest", "offset", "data"}:
            raise ValueError("Invalid checkpoint upload")
        manifest = checkpoint(payload["manifest"], allow_backup=True)
        attempt = _integer(payload["attempt"], "attempt", 1)
        offset = _integer(payload["offset"], "offset")
        if not isinstance(payload["data"], str) or len(payload["data"]) > 4 * ((CHUNK + 2) // 3):
            raise ValueError("Checkpoint chunks are limited to 512 KiB")
        try:
            data = base64.b64decode(payload["data"], validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("Invalid checkpoint bytes") from error
        if len(data) > CHUNK or offset + len(data) > manifest["size"]:
            raise ValueError("Checkpoint chunk exceeds declared size")
        key = (payload["job_id"], attempt, manifest["sha256"])
        with self.lock:
            if not hasattr(self, "execution_upload_locks"):
                self.execution_upload_locks = weakref.WeakValueDictionary()
            guard = self.execution_upload_locks.setdefault(key, threading.Lock())
        with guard:
            with self.lock:
                row = self._find_job(payload["job_id"])
                current_execution = self._execution_fence(row, node_id, payload["generation"])
                if current_execution and row["attempt"] == attempt and row["state"] in ("succeeded", "canceled"):
                    return {"offset": manifest["size"], "complete": True, "discarded": True, "manifest": manifest}
                if manifest.get("backup_only") and json.loads(row["spec"]).get("resume_supported") is not False:
                    raise APIError(409, "Native backup requires a non-resumable job")
                previous = self.db.execute("SELECT * FROM execution_checkpoint_uploads WHERE job_id=? AND attempt=? AND sha256=?", key).fetchone()
                if previous and previous["generation"] != payload["generation"]:
                    raise APIError(403, "Checkpoint receipt belongs to a different execution generation")
                if previous and json.loads(previous["manifest"]) != manifest:
                    raise APIError(409, "Checkpoint metadata changed")
                if previous and previous["complete"]:
                    return {"offset": manifest["size"], "complete": True, "manifest": manifest}
                if not current_execution or row["attempt"] != attempt:
                    raise APIError(409, "Checkpoint execution is no longer current")
                self.db.execute("INSERT OR IGNORE INTO execution_checkpoint_uploads(job_id,attempt,generation,sha256,manifest) VALUES (?,?,?,?,?)",
                                (key[0], attempt, row["generation"], key[2], json.dumps(manifest)))
            target = safe_child(self.root, "execution-checkpoints/" + row["id"] + "/" + manifest["sha256"])
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_suffix(".partial")
            # Recover a crash between publishing immutable bytes and committing its receipt.
            if target.is_file() and target.stat().st_size == manifest["size"] and sha256_file(target) == manifest["sha256"]:
                return self._confirm_checkpoint(key, manifest)
            current = partial.stat().st_size if partial.exists() else 0
            if data and offset == current:
                with partial.open("ab") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                current += len(data)
            elif data:
                return {"offset": current, "complete": False}
            if not partial.exists() and manifest["size"] == 0:
                partial.touch()
            if current == manifest["size"]:
                if sha256_file(partial) != manifest["sha256"]:
                    partial.unlink()
                    raise APIError(409, "Checkpoint checksum mismatch; retry from offset zero")
                os.replace(partial, target)
                return self._confirm_checkpoint(key, manifest)
            return {"offset": current, "complete": False}

    def download_execution_checkpoint(self, node_id, payload):
        from .hub import APIError, _integer
        if not isinstance(payload, dict) or set(payload) != {"job_id", "generation", "offset"}:
            raise ValueError("Invalid checkpoint download")
        offset = _integer(payload["offset"], "offset")
        with self.lock:
            row = self._find_job(payload["job_id"])
            if not self._execution_fence(row, node_id, payload["generation"]) or not row["resume_checkpoint"]:
                raise APIError(403, "No checkpoint assigned to this execution")
            manifest = json.loads(row["resume_checkpoint"])
        if offset > manifest["size"]:
            raise ValueError("Checkpoint offset is beyond file size")
        path = safe_child(self.root, "execution-checkpoints/" + row["id"] + "/" + manifest["sha256"])
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(CHUNK)
        return {"manifest": manifest, "offset": offset, "data": base64.b64encode(data).decode("ascii"), "complete": offset + len(data) == manifest["size"]}
