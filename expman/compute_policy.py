"""Availability is independent of connectivity and of resource authorization."""
from __future__ import annotations

import copy
import ctypes
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import statistics

from . import node_catalog
from .common import now

CAPABILITY = "dynamic-compute-v1"
CONTROL_CAPABILITY = "compute-control-v2"
MODES = {"available": 0, "drain": 1, "stop": 2, "release": 3}


def number(value, name, maximum=10**12, minimum=0):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not minimum <= value <= maximum):
        raise ValueError("Invalid " + name)
    return value


def validate(value):
    allowed = {"revision", "kind", "mode", "until", "reason", "require_ac", "reliability",
               "maintenance", "risk_windows"}
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("Invalid compute policy fields")
    value = copy.deepcopy(value)
    revision = number(value.setdefault("revision", 0), "revision", 2**53 - 2)
    if type(revision) is not int:
        raise ValueError("revision must be an integer")
    if value.setdefault("kind", "shared") not in ("stable", "shared", "portable"):
        raise ValueError("Unknown node kind")
    if value.setdefault("mode", "available") not in (*MODES, "drain_release"):
        raise ValueError("mode must be available, drain, drain_release, stop or release")
    if value.setdefault("until", None) is not None:
        number(value["until"], "until")
    reason = value.setdefault("reason", "")
    if not isinstance(reason, str) or len(reason) > 300:
        raise ValueError("reason must contain at most 300 characters")
    if type(value.setdefault("require_ac", False)) is not bool:
        raise ValueError("require_ac must be boolean")
    number(value.setdefault("reliability", 1), "reliability", 1)
    entries = value.setdefault("maintenance", [])
    if not isinstance(entries, list) or len(entries) > 100:
        raise ValueError("maintenance must contain at most 100 windows")
    for item in entries:
        if not isinstance(item, dict) or set(item) - {"start", "end", "reason"}:
            raise ValueError("Invalid maintenance window")
        number(item.get("start"), "maintenance.start")
        number(item.get("end"), "maintenance.end")
        if item["start"] >= item["end"]:
            raise ValueError("Maintenance end must follow start")
        if not isinstance(item.setdefault("reason", "维护"), str) or len(item["reason"]) > 300:
            raise ValueError("Invalid maintenance reason")
    entries = value.setdefault("risk_windows", [])
    if not isinstance(entries, list) or len(entries) > 32:
        raise ValueError("risk_windows must contain at most 32 windows")
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"window", "risk"}:
            raise ValueError("Risk windows require window and risk")
        if not isinstance(item["window"], str) or not re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", item["window"]):
            raise ValueError("Risk windows use HH:MM-HH:MM")
        number(item["risk"], "risk", 1)
    return value


def evaluate(policy, snapshot=None, timestamp=None):
    snapshot, timestamp = snapshot or {}, now() if timestamp is None else timestamp
    mode = policy.get("mode", "available")
    if mode == "drain_release":
        mode = "drain"
    expired = policy.get("until") is not None and timestamp >= policy["until"]
    until = None if expired else policy.get("until")
    if expired:
        mode = "available"
    manual_block = mode != "available"
    reason = (policy.get("reason") if not expired else "") or {"release": "临时释放训练资源", "stop": "停止实验并暂停接单", "drain": "暂停接单，现有实验继续"}.get(mode, "可提供算力")
    stop = mode in ("stop", "release")
    available_seconds = None
    for window in policy.get("maintenance", []):
        if window["start"] <= timestamp < window["end"]:
            mode, stop, reason = "release", True, window.get("reason", "维护")
            until = (max(until, window["end"]) if until is not None else None) if manual_block else max(until or 0, window["end"])
        elif window["start"] > timestamp:
            seconds = window["start"] - timestamp
            available_seconds = min(available_seconds, seconds) if available_seconds is not None else seconds
    if policy.get("require_ac") and snapshot.get("ac_power") is not True:
        mode, stop, reason = "release", True, "未接电源" if snapshot.get("ac_power") is False else "供电状态未知，等待确认"
        until = None
    risk = 1 - policy.get("reliability", 1)
    clock = snapshot.get("local_time", "")
    if re.fullmatch(r"\d{2}:\d{2}", str(clock)):
        point = int(clock[:2]) * 60 + int(clock[3:])
        for item in policy.get("risk_windows", []):
            start, end = item["window"].split("-")
            lo, hi = int(start[:2]) * 60 + int(start[3:]), int(end[:2]) * 60 + int(end[3:])
            if (lo < hi and lo <= point < hi) or (lo > hi and (point >= lo or point < hi)) or lo == hi:
                risk = max(risk, item["risk"])
    return {"available": mode == "available", "stopping": stop, "mode": mode,
            "release_resources": mode == "release",
            "reason": reason, "until": until, "risk": risk,
            "available_seconds": available_seconds, "revision": policy.get("revision", 0)}


def apply(snapshot, policy):
    snapshot["compute_policy"] = policy
    availability = evaluate(policy, snapshot)
    availability["source"] = "center"
    local = snapshot.get("local_compute_policy")
    if local is not None:
        local_availability = evaluate(validate(local), snapshot)
        local_availability["source"] = "local"
        current = availability
        if (not local_availability["available"] and
                MODES[local_availability["mode"]] >= MODES[availability["mode"]]):
            availability = local_availability
        availability["risk"] = max(current["risk"], local_availability["risk"])
        horizons = [item for item in (current["available_seconds"], local_availability["available_seconds"]) if item is not None]
        availability["available_seconds"] = min(horizons) if horizons else None
    if snapshot.get("node_mode") == "drain" and availability["available"]:
        availability.update(mode="drain", available=False, stopping=False, release_resources=False,
                            source="node_mode", until=None, reason="节点开关已暂停接单，当前实验继续")
    snapshot["availability"] = availability
    if not snapshot["availability"]["available"]:
        snapshot.setdefault("policy", {})["run_enabled"] = False
    return snapshot


def validate_snapshot(snapshot):
    if snapshot.get("ac_power") is not None and type(snapshot["ac_power"]) is not bool:
        raise ValueError("ac_power must be boolean or unknown")
    if "local_compute_policy" in snapshot:
        validate(snapshot["local_compute_policy"])
    if "compute_policy_revision" in snapshot:
        revision = number(snapshot["compute_policy_revision"], "compute_policy_revision", 2**53 - 2)
        if type(revision) is not int:
            raise ValueError("compute_policy_revision must be an integer")
    availability = snapshot.get("availability")
    if availability is not None:
        if not isinstance(availability, dict):
            raise ValueError("availability must be an object")
        for key in ("available", "stopping", "release_resources"):
            if key in availability and type(availability[key]) is not bool:
                raise ValueError("availability." + key + " must be boolean")
        if "risk" in availability:
            number(availability["risk"], "availability.risk", 1)
        if availability.get("available_seconds") is not None:
            number(availability["available_seconds"], "available_seconds")
        if "reason" in availability and (not isinstance(availability["reason"], str) or len(availability["reason"]) > 300):
            raise ValueError("Invalid availability reason")
    control = snapshot.get("compute_control")
    if control is not None:
        if not isinstance(control, dict) or control.get("phase") not in (
                "available", "admission_paused", "stopping", "stopped", "releasing", "released", "blocked"):
            raise ValueError("Invalid compute control receipt")
        if control.get("mode") not in MODES or not isinstance(control.get("intent"), str) or not re.fullmatch(r"[0-9a-f]{64}", control["intent"]):
            raise ValueError("Invalid compute control intent")
        policy = control.get("policy")
        if not isinstance(policy, dict) or set(policy) != {"mode", "revision", "source", "until", "reason"} or control_intent(policy) != control["intent"]:
            raise ValueError("Invalid compute control policy binding")
        if control["mode"] != policy.get("mode"):
            raise ValueError("Compute control mode does not match policy")
        for key in ("experiments_stopped", "resources_released"):
            if type(control.get(key)) is not bool:
                raise ValueError("Invalid compute control confirmation")
        number(control.get("observed_at"), "compute control observation time")
        if not isinstance(control.get("detail"), str) or len(control["detail"]) > 1000:
            raise ValueError("Invalid compute control detail")
        if (control["phase"] == "released") != control["resources_released"] or control["resources_released"] and (
                not control["experiments_stopped"] or control["mode"] != "release"):
            raise ValueError("Invalid resource release confirmation")
        if control["phase"] == "stopped" and (not control["experiments_stopped"] or control["mode"] != "stop"):
            raise ValueError("Invalid experiment stop confirmation")


def control_intent(availability):
    """Bind an execution receipt to the effective policy, including local holds."""
    import hashlib
    fields = {key: availability.get(key) for key in ("mode", "revision", "source", "until", "reason")}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def control_matches(snapshot):
    receipt = snapshot.get("compute_control") or {}
    return receipt.get("intent") == control_intent(snapshot.get("availability") or {})


def ac_power():
    """Query the host, including Windows when the agent is inside WSL."""
    try:
        if os.name == "nt":
            class Power(ctypes.Structure):
                _fields_ = [("ac", ctypes.c_ubyte), ("battery", ctypes.c_ubyte),
                            ("percent", ctypes.c_ubyte), ("reserved", ctypes.c_ubyte),
                            ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]
            power = Power()
            return bool(power.ac) if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(power)) and power.ac in (0, 1) else None
        if sys.platform == "linux":
            for source in Path("/sys/class/power_supply").glob("*"):
                if (source / "type").read_text().strip() in ("Mains", "USB", "USB_C"):
                    return (source / "online").read_text().strip() == "1"
            if "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower():
                command = ("Add-Type -AssemblyName System.Windows.Forms; "
                           "[System.Windows.Forms.SystemInformation]::PowerStatus.PowerLineStatus.ToString()")
                result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                        capture_output=True, text=True, timeout=3, shell=False)
                return {"Online": True, "Offline": False}.get(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS node_compute_policies (node_id TEXT PRIMARY KEY REFERENCES nodes(id), value TEXT NOT NULL)")


class ComputePolicyHubMixin:
    def _compute_policy(self, node_id):
        row = self.db.execute("SELECT value FROM node_compute_policies WHERE node_id=?", (node_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_compute_policy(self, payload):
        from .hub import APIError
        from . import host_control
        if not isinstance(payload, dict) or not {"node_id", "policy"} <= set(payload) or set(payload) - {"node_id", "policy", "expected_node_mode", "activate_runtime"}:
            raise ValueError("node_id and policy are required")
        unified = "expected_node_mode" in payload
        if unified and payload["expected_node_mode"] not in ("run", "drain"):
            raise ValueError("expected_node_mode must be run or drain")
        desired = validate(payload["policy"])
        activate = payload.get("activate_runtime", False)
        if type(activate) is not bool or (activate and (not unified or desired["mode"] != "available" or desired["until"] is not None)):
            raise ValueError("Runtime activation requires an explicit request to resume admissions")
        with self.transaction():
            row = self.db.execute("SELECT snapshot,mode FROM nodes WHERE id=?", (payload["node_id"],)).fetchone()
            if row is None:
                raise APIError(404, "Unknown node")
            capabilities = json.loads(row[0]).get("capabilities", [])
            if CAPABILITY not in capabilities and not activate:
                raise APIError(409, "请先升级 Worker 并等待连接，再设置可用策略")
            if desired["mode"] == "drain_release" and CONTROL_CAPABILITY not in capabilities:
                raise APIError(409, "请先升级 Worker，队列释放需要节点回报正在执行的实验数量")
            if desired["mode"] == "stop" and CONTROL_CAPABILITY not in capabilities:
                raise APIError(409, "请先升级 Worker，当前版本不能区分停止实验与释放资源")
            previous = self._compute_policy(payload["node_id"])
            revision = previous["revision"] if previous else 0
            same = previous and all(desired[k] == previous[k] for k in desired if k != "revision")
            replay = same and desired["revision"] == revision - 1
            if unified and row["mode"] != payload["expected_node_mode"] and not (replay and row["mode"] == "run"):
                raise APIError(409, "节点暂停状态已变化，请关闭后重新打开")

            def finish(policy):
                if unified:
                    # Move the old admission gate into the revisioned policy so
                    # pause expiry and resume cannot leave a second hidden hold.
                    self.db.execute("UPDATE nodes SET mode='run' WHERE id=?", (payload["node_id"],))
                    self.db.execute("DELETE FROM agent_managed_policies WHERE kind='node_mode' AND target=?", (payload["node_id"],))
                self._assign()
                return {"policy": policy, **({"node_mode": "run"} if unified else {})}

            if replay and activate:
                if not self.db.execute("SELECT 1 FROM node_host_activation WHERE node_id=? AND revision=?",
                                       (payload["node_id"], revision)).fetchone():
                    raise APIError(409, "此恢复请求已变化，请重新打开节点操作")
                return finish(previous)
            if same and desired["revision"] in (revision, revision - 1) and not activate:
                return finish(previous)
            if desired["revision"] != revision:
                raise APIError(409, "可用策略已变化，请重新载入")
            desired["revision"] += 1
            if activate:
                host_control.validate_activation(self, payload["node_id"])
                self.db.execute("INSERT OR REPLACE INTO node_host_activation(node_id,revision) VALUES (?,?)",
                                (payload["node_id"], desired["revision"]))
            self.db.execute("INSERT OR REPLACE INTO node_compute_policies VALUES (?,?)", (payload["node_id"], json.dumps(desired, allow_nan=False)))
            return finish(desired)

    def _advance_release_queue(self, node_id, policy, snapshot, finished_running):
        """Called only in the transaction accepting a current Worker heartbeat."""
        availability = snapshot["availability"]
        if availability["mode"] != "drain" or (policy["until"] is not None and policy["until"] <= now()):
            return
        if not finished_running:
            # Idle is confirmed by a matching admission pause, never by silence,
            # an old receipt, or a gap in the Center's reports.
            receipt = snapshot.get("compute_control") or {}
            if (not control_matches(snapshot) or receipt.get("phase") != "admission_paused"
                    or type(receipt.get("active_jobs")) is not int or receipt["active_jobs"] != 0
                    or self.db.execute("SELECT 1 FROM job_summaries WHERE node_id=? AND state IN ('starting','running') LIMIT 1",
                                       (node_id,)).fetchone()):
                return
        release = dict(policy, mode="release", revision=policy["revision"] + 1,
                       reason="队列释放资源：首个实验已结束" if finished_running else "队列释放资源：当前无运行实验")
        self.db.execute("UPDATE node_compute_policies SET value=? WHERE node_id=?", (json.dumps(release), node_id))
        apply(snapshot, release)

    def _scheduling_nodes(self):
        from .hub_read_model import workload_keys, TERMINAL_SQL
        from .host_control import blocks_scheduling
        nodes = []
        timestamp = now()
        host_reports = {row["node_id"]: row for row in self.db.execute(
            "SELECT node_id,value,updated FROM node_host_control WHERE updated>=?", (timestamp - 45,))}
        for row in self.db.execute("SELECT * FROM nodes"):
            node = dict(row)
            node["snapshot"] = node_catalog.hydrate(self.db, node["id"], json.loads(node["snapshot"]))
            policy = self._compute_policy(node["id"])
            if policy:
                apply(node["snapshot"], policy)
            if blocks_scheduling(host_reports.get(node["id"]), timestamp):
                node["snapshot"].setdefault("policy", {})["run_enabled"] = False
            nodes.append(node)
        by_id = {node["id"]: node for node in nodes}
        samples = {}
        keys = workload_keys(self.db)
        rows = self.db.execute("SELECT id,node_id,state,timing,generation FROM job_summaries WHERE node_id IS NOT NULL ORDER BY updated DESC,id").fetchall()
        for row in rows:
            if row["state"] != "succeeded" or row["generation"] != 1 or not row["timing"]:
                continue
            timing = json.loads(row["timing"])
            if timing.get("complete") and timing.get("elapsed_seconds", 0) > 0:
                values = samples.setdefault((row["node_id"], keys[row["id"]]), [])
                if len(values) < 10:
                    values.append(timing["elapsed_seconds"])
        for node in nodes:
            node["performance"] = {key: statistics.median(values) for (identity, key), values in samples.items() if identity == node["id"]}
            node["queued_work_seconds"] = 0
        for row in self.db.execute(f"SELECT id,spec,node_id,timing FROM job_summaries WHERE node_id IS NOT NULL AND state NOT IN ({TERMINAL_SQL})"):
            node = by_id[row["node_id"]]
            spec = json.loads(row["spec"])
            elapsed = json.loads(row["timing"]).get("elapsed_seconds", 0) if row["timing"] else 0
            measured = node["performance"].get(keys[row["id"]])
            duration = (max(.1, measured) if measured is not None else
                        (spec.get("planning", {}).get("expected_seconds") or 300) /
                        max(.1, float(node.get("snapshot", {}).get("policy", {}).get("speed", 1))))
            node["queued_work_seconds"] += max(1, duration - elapsed)
        return nodes
