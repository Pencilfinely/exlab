"""Admission against per-device telemetry and local resource policies."""
from __future__ import annotations

import copy
import math
import hashlib
import json
import re
from .common import now
from . import execution_lease
from .gpu_reservation import ANCHOR_MB


def _valid_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_a6000(gpu):
    return bool(re.search(r"\bA6000\b", str(gpu.get("name", "")), re.I))


def _available_for_start(gpu, resources, heartbeat_age=0):
    if not is_a6000(gpu):
        return True
    free = gpu.get("free_mb")
    utilization = gpu.get("utilization_pct")
    age = gpu.get("sample_age_seconds")
    # Old workers lack the utilization sample and in-process reservation.
    # Leave these tasks queued across a rolling upgrade.
    return (_valid_number(age) and 0 <= age + heartbeat_age <= 20
            and _valid_number(utilization) and 0 <= utilization < 90
            and _valid_number(free) and _valid_number(gpu.get("total_mb"))
            and resources["gpu_memory_mb"] + gpu.get("reserve_mb", 2048) + ANCHOR_MB <= free <= gpu["total_mb"]
            and not (gpu.get("active") and (resources["exclusive"] or gpu.get("max_jobs", 1) == 1)))


def in_window(snapshot):
    if snapshot.get("availability", {}).get("available") is False:
        return False
    policy = snapshot.get("policy", {})
    if not policy.get("run_enabled", True):
        return False
    windows = policy.get("windows", [])
    if not windows:
        return True
    clock = snapshot.get("local_time")
    if not isinstance(clock, str):
        return False
    try:
        hour, minute = map(int, clock.split(":"))
        point = hour * 60 + minute
        for window in windows:
            start, end = window.split("-")
            ah, am = map(int, start.split(":"))
            bh, bm = map(int, end.split(":"))
            lo, hi = ah * 60 + am, bh * 60 + bm
            if (lo <= hi and lo <= point < hi) or (lo > hi and (point >= lo or point < hi)):
                return True
    except (ValueError, TypeError):
        return False
    return False


def eligible(task, snapshot, *, heartbeat_age=0, assigned=0):
    planning = task.get("planning", {})
    capabilities = snapshot.get("capabilities", [])
    if planning.get("lease_seconds") and execution_lease.CAPABILITY not in capabilities:
        return False
    if planning.get("restart_on_loss") and execution_lease.RESTART_CAPABILITY not in capabilities:
        return False
    if not in_window(snapshot):
        return False
    if not set(task.get("tags", [])).issubset(snapshot.get("tags", [])):
        return False
    if not set(task.get("assets", [])).issubset(snapshot.get("assets", [])):
        return False
    resources = task["resources"]
    gpu_uuids = task.get("scheduling", {}).get("gpu_uuids", [])
    # Older workers ignore GPU constraints; never assign constrained work to them.
    if gpu_uuids and "scheduler-v2" not in snapshot.get("capabilities", []):
        return False
    policy = snapshot.get("policy", {})
    if resources["cpu"] > policy.get("cpu_budget", 4) or resources["ram_mb"] > policy.get("ram_budget_mb", 8192):
        return False
    if task.get("backend") == "demo":
        return bool(snapshot.get("allow_demo", False))
    if task["source"]["repo"] not in snapshot.get("allowed_repos", []):
        return False
    profiles = snapshot.get("profiles", {})
    matching = {x["profile"] for x in task["environments"] if profiles.get(x["profile"]) == x["image"]}
    gpus = snapshot.get("gpus", [])
    usable = [gpu for gpu in gpus if _valid_number(gpu.get("total_mb"))
              and (not gpu_uuids or gpu.get("uuid") in gpu_uuids)
              and _available_for_start(gpu, resources, heartbeat_age)
              and gpu["total_mb"] - gpu.get("reserve_mb", 2048) >= resources["gpu_memory_mb"]
              and gpu.get("max_jobs", 1) > 0 and matching.intersection(gpu.get("profiles", []))]
    # Do not dispatch a batch of exclusive jobs against one idle A6000.
    if assigned and resources.get("exclusive") and all(is_a6000(gpu) for gpu in gpus):
        pending = assigned - sum(bool(gpu.get("active")) for gpu in gpus)
        if pending >= len(usable):
            return False
    return bool(usable)


def ram_headroom(snapshot, active):
    """MiB left for another task under both the policy and host limits."""
    free = snapshot.get("free_ram_mb")
    if not _valid_number(free) or free < 0:
        return None
    reserved = {}
    for item in active:
        gpu = item.get("gpu_uuid")
        reserved[gpu] = reserved.get(gpu, 0) + item["spec"]["resources"]["ram_mb"]
    total = sum(reserved.values())
    # MemAvailable already excludes anonymous pages. Credit each verified
    # allocation once, never external memory, file cache or another GPU's jobs.
    resident = 0
    for gpu in snapshot.get("gpus", []):
        measured = gpu.get("active_ram_mb")
        if type(measured) is int and measured > 0 and gpu.get("uuid"):
            resident += min(measured, reserved.pop(gpu["uuid"], 0))
    budget = snapshot.get("policy", {}).get("ram_budget_mb", 8192)
    return max(0, min(budget - total, free - (total - resident)))


def select_device(task, snapshot, active):
    if not eligible(task, snapshot):
        return None
    policy = snapshot.get("policy", {})
    resources = task["resources"]
    if len(active) >= policy.get("max_running", 2):
        return None
    used_cpu = sum(item["spec"]["resources"]["cpu"] for item in active)
    if used_cpu + resources["cpu"] > policy.get("cpu_budget", 4):
        return None
    if task["backend"] == "demo":
        used_ram = sum(item["spec"]["resources"]["ram_mb"] for item in active)
        if used_ram + resources["ram_mb"] > policy.get("ram_budget_mb", 8192):
            return None
        return {"gpu_uuid": None, "environment": None}
    headroom, disk = ram_headroom(snapshot, active), snapshot.get("disk_free_mb")
    if headroom is None or not _valid_number(disk):
        return None
    if headroom < resources["ram_mb"] or disk < policy.get("min_disk_free_mb", 1024):
        return None
    profiles = snapshot.get("profiles", {})
    candidates = []
    for gpu in snapshot.get("gpus", []):
        gpu_uuids = task.get("scheduling", {}).get("gpu_uuids", [])
        if gpu_uuids and gpu.get("uuid") not in gpu_uuids:
            continue
        if not _valid_number(gpu.get("free_mb")) or gpu["free_mb"] < 0:
            continue
        if not _available_for_start(gpu, resources):
            continue
        colocated = [item for item in active if item.get("gpu_uuid") == gpu["uuid"]]
        if len(colocated) >= gpu.get("max_jobs", 1):
            continue
        if colocated and (resources["exclusive"] or any(i["spec"]["resources"]["exclusive"] for i in colocated)):
            continue
        reserved = sum(item["spec"]["resources"]["gpu_memory_mb"] for item in colocated)
        # Total-used VRAM cannot offset this reservation: it may all belong to
        # external workloads. Only measured free VRAM is available for sharing.
        available = gpu["free_mb"] - gpu.get("reserve_mb", 2048) - reserved
        if available < resources["gpu_memory_mb"]:
            continue
        environment = next((env for env in task["environments"]
                            if profiles.get(env["profile"]) == env["image"]
                            and env["profile"] in gpu.get("profiles", [])), None)
        if environment:
            rank = (gpu["utilization_pct"], -available) if is_a6000(gpu) else (0, available)
            candidates.append((rank, gpu, environment))
    if not candidates:
        return None
    # A6000: prefer quieter cards with more headroom. Other cards retain best fit.
    _, gpu, environment = min(candidates, key=lambda item: item[0])
    choice = {"gpu_uuid": gpu["uuid"], "environment": environment}
    if is_a6000(gpu):
        choice["vram_margin_mb"] = gpu.get("reserve_mb", 2048)
    return choice


def _matching_template(task, snapshot):
    return next((template for template in snapshot.get("task_templates", [])
                 if template.get("project_bundle_id") == task.get("project_bundle_id")
                 and template.get("experiment_id") == task.get("experiment_id")), None)


def _bind_project(task, snapshot, original):
    """Rebind deployment paths and environments without changing experiment inputs."""
    if not task.get("project_bundle_id"):
        return task
    template = _matching_template(task, snapshot)
    if template is None:
        return None
    bound = copy.deepcopy(task)
    bound["source"] = copy.deepcopy(template["source"])
    bound["environments"] = copy.deepcopy(template["environments"])
    deployed_tags = task.get("deployment_tags", original.get("tags", []) if original else [])
    extra_tags = [tag for tag in task.get("tags", []) if tag not in deployed_tags and not tag.startswith("hnode-")]
    bound["tags"] = list(dict.fromkeys(template.get("tags", []) + extra_tags))
    bound["deployment_tags"] = list(template.get("tags", []))
    aliases = template.get("asset_aliases", {})
    bound["assets"] = list(dict.fromkeys(aliases.get(asset, asset) for asset in task.get("assets", [])))
    if aliases:
        bound["asset_aliases"] = copy.deepcopy(aliases)
    return bound


def recovery_restrictions(task):
    scheduling = task.get("scheduling", {})
    restrictions = []
    if scheduling.get("mode") == "manual" or len(scheduling.get("node_ids", [])) == 1:
        restrictions.append("任务只允许一台节点接单。可将原节点设为偏好，并允许备用节点。")
    if scheduling.get("gpu_uuids"):
        restrictions.append("任务限定了显卡。备用节点需要有一张同样在允许列表中的显卡。")
    inputs = json.dumps([task.get("command", []), task.get("params", {})])
    if re.search(r"(?i)GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", inputs):
        restrictions.append("训练命令或参数内含物理显卡 UUID。请使用运行时分配的设备，避免换卡后启动失败。")
    return restrictions


def recovery_summary(task, assigned, nodes, counts):
    effective = assigned["spec"] if assigned else task
    settings = effective.get("planning", {})
    owner = assigned["node_id"] if assigned else None
    seconds = settings.get("lease_seconds")
    mode = "restart" if seconds and settings.get("restart_on_loss") else "checkpoint" if seconds else "none"
    backup = None
    if seconds and owner:
        other = [n for n in nodes if n["id"] != owner and execution_lease.CAPABILITY in n["snapshot"].get("capabilities", [])]
        choice = choose_assignment(effective, other, counts)
        if choice:
            backup = choice["node_id"]
    return {"mode": mode, "lease_seconds": seconds, "backup_node_id": backup,
            "restrictions": recovery_restrictions(task)}


def choose_assignment(task, nodes, counts):
    """Return an eligible node and the exact node-local spec to persist atomically."""
    planning = task.get("planning", {})
    supports_lease = (planning.get("migrate") is not False and task.get("backend") == "docker"
                      and task.get("result_delivery", {}).get("mode") == "lightweight")
    resumable = task.get("resume_supported") is True
    scheduling = task.get("scheduling", {})
    command = task.get("command") or []
    python_entry = bool(command and re.fullmatch(r"python(?:3(?:\.\d+)?)?", command[0].rsplit("/", 1)[-1]))
    default_restart = (supports_lease and not resumable and python_entry
                       and "restart_on_loss" not in planning and not recovery_restrictions(task))
    if supports_lease and (resumable or planning.get("restart_on_loss")) and "lease_seconds" not in planning:
        task = {**task, "planning": {**planning, "lease_seconds": execution_lease.DEFAULT_SECONDS}}
    restart_task = task
    if default_restart:
        restart_task = {**task, "planning": {**planning, "restart_on_loss": True,
                                            "lease_seconds": execution_lease.DEFAULT_SECONDS}}
    candidates = []
    timestamp = now()
    original = None
    if task.get("project_bundle_id"):
        for node in nodes:
            template = _matching_template(task, node.get("snapshot", {}))
            if template and template.get("source") == task.get("source"):
                original = template
                break
    allowed = scheduling.get("node_ids", [])
    preferred = scheduling.get("preferred_node_ids", [])
    for node in nodes:
        if allowed and node["id"] not in allowed:
            continue
        snapshot = node.get("snapshot", {})
        if task.get("result_delivery", {}).get("mode") == "lightweight" and "experiment-results-v1" not in snapshot.get("capabilities", []):
            continue
        if timestamp - node.get("last_seen", 0) > 45 or node.get("mode", "run") != "run":
            continue
        supports_restart = {execution_lease.CAPABILITY, execution_lease.RESTART_CAPABILITY}.issubset(
            snapshot.get("capabilities", []))
        node_task = restart_task if default_restart and supports_restart else task
        bound = _bind_project(node_task, snapshot, original)
        policy = snapshot.get("policy", {})
        count = counts.get(node["id"], 0)
        if count >= policy.get("max_prefetch", 4):
            continue
        age = max(0, timestamp - node["last_seen"])
        if bound is None or not eligible(bound, snapshot, heartbeat_age=age, assigned=count):
            continue
        duration = duration_estimate(task, node)
        queued = node.get("queued_work_seconds", count * duration)
        availability = snapshot.get("availability", {})
        remaining = availability.get("available_seconds")
        can_resume = resumable or task.get("backend") == "demo"
        if remaining is not None and queued + duration > remaining and not can_resume:
            continue
        risk = availability.get("risk", 0)
        rank = preferred.index(node["id"]) if node["id"] in preferred else len(preferred)
        candidates.append((default_restart and not supports_restart, rank,
                           (queued + duration) * (1 + risk * (1 if can_resume else 4)), node["id"], bound))
    if not candidates:
        return None
    _, _, _, node_id, spec = min(candidates, key=lambda value: value[:4])
    return {"node_id": node_id, "spec": spec}


def workload_key(task):
    params = {key: value for key, value in task.get("params", {}).items() if key != "seed"}
    identity = [task.get("project_bundle_id"), task.get("algorithm"), task.get("experiment_id"),
                task.get("source", {}).get("repo") if not task.get("project_bundle_id") and task.get("source") else None,
                task.get("source", {}).get("commit") if task.get("source") else None,
                task.get("command"), params, task.get("resources")]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()


def duration_estimate(task, node):
    measured = node.get("performance", {}).get(workload_key(task))
    if measured is not None:
        return max(0.1, measured)
    expected = task.get("planning", {}).get("expected_seconds") or 300
    return expected / max(0.1, float(node.get("snapshot", {}).get("policy", {}).get("speed", 1)))


def choose_node(task, nodes, counts):
    assignment = choose_assignment(task, nodes, counts)
    return assignment["node_id"] if assignment else None
