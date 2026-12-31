"""Durable, single-owner execution node. Docker is invoked only through argv.

The built-in CPU demonstration is the only program this agent runs on the host.
Scientific commands run in explicitly approved images with read-only inputs.
"""
from __future__ import annotations

import base64
import copy
import csv
import ctypes
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse

from . import common, scheduler, node_policy, node_catalog
from . import compute_policy, execution_lease, worker_database, profile_checkpoint

TERMINAL = {"succeeded", "failed", "paused", "interrupted", "canceled"}
ACTIVE = {"starting", "running"}


def _comparable_spec(spec):
    normalized = common.validate_task(spec)
    if "result_delivery" not in spec:
        normalized["result_delivery"]["mode"] = "legacy"
    return normalized


def _new_timing(complete=True):
    return {"started_at": None, "finished_at": None, "elapsed_seconds": 0.0,
            "segment_started_at": None, "last_observed_at": None, "complete": complete}


def _linux_boot():
    """Identify the running kernel and date pre-upgrade Docker attempts on Linux/WSL."""
    if sys.platform == "linux":
        try:
            identity = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            for line in Path("/proc/stat").read_text().splitlines():
                if line.startswith("btime "):
                    return identity, int(line.split()[1])
            return identity, None
        except (OSError, ValueError):
            pass
    return None, None


def _docker_timestamp(value):
    """Docker uses an all-zero date for containers that have never run."""
    if not isinstance(value, str) or value.startswith("0001-"):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if match is None:
        return None
    whole, fraction, offset = match.groups()
    # Python 3.10 accepts only three or six fractional digits, while Docker
    # emits RFC3339Nano timestamps with up to nine. Preserve timezone offsets.
    value = whole + ("." + fraction.ljust(6, "0")[:6] if fraction else "") + offset
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def inspect_update_state(db, *, preserve_experiments=False):
    """Read one durable snapshot without opening an Agent or changing task state."""
    # Older databases can be inspected read-only before the first upgraded start.
    indexed = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='tasks_reports'").fetchone()
    source = "tasks t INDEXED BY tasks_reports" if indexed else "tasks t"
    terminal = ",".join("?" for _ in TERMINAL)
    active, reports, archives, invalid = db.execute(f"""
        SELECT COUNT(*) FILTER (WHERE json_extract(t.record,'$.state') NOT IN ({terminal})),
               COUNT(*) FILTER (WHERE json_extract(t.record,'$.seq') > COALESCE(a.seq,0)),
               COUNT(*) FILTER (WHERE json_extract(t.record,'$.state') IN ({terminal})
                                AND json_type(t.record,'$.archive_scanned') IS NOT 'true'),
               COUNT(*) FILTER (WHERE json_extract(t.record,'$.state') IS NULL
                                OR json_extract(t.record,'$.id') IS NOT t.id
                                OR typeof(json_extract(t.record,'$.seq')) != 'integer')
        FROM {source} LEFT JOIN report_acks a ON a.job_id=t.id
    """, (*TERMINAL, *TERMINAL)).fetchone()
    if invalid:
        raise ValueError("Invalid worker task record")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "legacy_upload_policy" in tables:
        pending_uploads = db.execute("SELECT COUNT(*) FROM uploads u LEFT JOIN legacy_upload_policy p "
            "ON p.job_id=u.job_id AND p.name=u.name AND p.sha=u.sha WHERE u.complete=0 "
            "AND COALESCE(p.disposition,'automatic')!='retained'").fetchone()[0]
    else:
        pending_uploads = db.execute("SELECT COUNT(*) FROM uploads WHERE complete=0").fetchone()[0]
    if "node_results" in tables:
        pending_uploads += db.execute("SELECT COUNT(*) FROM node_results WHERE status!='delivered'").fetchone()[0]
        pending_uploads += db.execute("SELECT COUNT(*) FROM node_evidence WHERE transfer_status IN ('queued','uploading','retrying')").fetchone()[0]
    deliveries = db.execute("SELECT value FROM metadata WHERE key='project_deliveries'").fetchone()
    projects = json.loads(deliveries[0]) if deliveries else {}
    counts = {
        "active_jobs": active,
        "pending_reports": reports,
        "pending_archives": archives,
        "pending_uploads": pending_uploads,
        "pending_projects": sum(item["status"] not in ("installed", "failed", "deleted", "delete_failed") for item in projects.values()),
    }
    if not preserve_experiments:
        return {"ready_for_update": not any(counts.values()), **counts}
    # Docker execution, queues, acknowledgments and resumable transfers are
    # durable across a management-process replacement. Host demo processes
    # cannot be reattached, so their active execution remains a blocker.
    records = [json.loads(row[0]) for row in db.execute(
        f"SELECT record FROM {source} WHERE json_extract(record,'$.state') NOT IN ({terminal})", tuple(TERMINAL))]
    active_processes = sum(record["state"] in ACTIVE and record["spec"]["backend"] != "docker"
                           for record in records)
    unknown = sum(record["state"] not in TERMINAL | ACTIVE | {"assigned", "preparing", "ready"}
                  for record in records)
    return {**counts, "active_process_jobs": active_processes, "unknown_jobs": unknown,
            "queued_process_jobs": sum(record["state"] not in TERMINAL | ACTIVE
                                       and record["spec"]["backend"] != "docker" for record in records),
            "active_preparations": sum(record["state"] == "preparing" for record in records),
            "active_project_operations": sum(item["status"] in ("installing", "deleting") for item in projects.values()),
            "ready_for_update": not (active_processes or unknown)}


def _pid_alive(pid):
    """Read-only process existence test; os.kill(pid, 0) is unsafe on Windows."""
    if not pid:
        return False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _ram_mb(total=False):
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in
                ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "extended")]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return (status.total if total else status.available) // (1024 * 1024)
        return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:" if total else "MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def _free_ram_mb():
    return _ram_mb()


def _total_ram_mb():
    return _ram_mb(total=True)


def _container_anon_mb(container_id, *, cgroups=Path("/sys/fs/cgroup")):
    """Read the owned Docker cgroup by full ID, even across WSL PID namespaces."""
    if not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
        return 0
    for group in (cgroups / "docker" / container_id, cgroups / "system.slice" / f"docker-{container_id}.scope"):
        try:
            for field in (group / "memory.stat").read_text().splitlines():
                if field.startswith("anon "):
                    return max(0, int(field[5:])) // (1024 * 1024)
        except (OSError, ValueError):
            continue
    return 0


class Agent:
    @classmethod
    def inspect_config(cls, config_path):
        """Read-only diagnostics: no lock, database, recovery or directory creation."""
        item = object.__new__(cls)
        item.config_path = Path(config_path).resolve()
        item.config = common.read_json(item.config_path)
        root = Path(item.config["root"]).expanduser()
        item.root = (root if root.is_absolute() else item.config_path.parent / root).resolve()
        while not item.root.exists() and item.root != item.root.parent:
            item.root = item.root.parent
        item.mode = "run"
        item.preparation = None
        return item.snapshot()

    def __init__(self, config_path):
        self.config_path = Path(config_path).resolve()
        if (self.config_path.parent / 'migration-owner.json').exists():
            raise RuntimeError('节点已由迁移向导锁定；请完成迁移或恢复原节点后启动。')
        self.config = common.read_json(self.config_path)
        if not isinstance(self.config, dict):
            raise ValueError("Node config must be a JSON object")
        for key in ("node_id", "hub_url", "token", "root"):
            if not isinstance(self.config.get(key), str) or not self.config[key]:
                raise ValueError(f"Node config requires {key}")
        parsed = urllib.parse.urlsplit(self.config["hub_url"])
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            raise ValueError("hub_url must be an HTTP(S) origin without credentials")
        root = Path(self.config["root"]).expanduser()
        self.root = (root if root.is_absolute() else self.config_path.parent / root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = open(self.root / "agent.lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.lock.seek(0)
                if not self.lock.read(1):
                    self.lock.write(b"0")
                    self.lock.flush()
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.lock.close()
            raise RuntimeError(f"Another agent already owns {self.root}") from error
        self.closed = False
        self.db = None
        self.preparation = None
        self.prep_process = None
        self.prep_mutex = threading.Lock()
        self.project_delivery = None
        self.result_delivery = None
        self.execution_transfer = None
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        self.db = worker_database.connect(self.root / "node.sqlite3")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS report_acks (job_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS uploads (
                job_id TEXT, name TEXT, sha TEXT, size INTEGER, path TEXT,
                offset INTEGER DEFAULT 0, complete INTEGER DEFAULT 0,
                PRIMARY KEY(job_id,name,sha));
        """)
        self.db.commit()
        self.processes = {}
        self._running_containers = {}
        self.boot_id, self.boot_started_at = _linux_boot()
        self.online = False
        self.last_error = None
        self.closed = False
        self.preparation = None
        self.prep_process = None
        self.prep_mutex = threading.Lock()
        self.log_checked = {}
        self.mode = self._meta("hub_mode", "run")
        self.compute_policy = None
        saved_compute = self._meta("compute_policy", {})
        if saved_compute.get("node_id") == self.config["node_id"]:
            self.compute_policy = compute_policy.validate(saved_compute["value"]) if saved_compute.get("value") else None
        self.power_checked = 0
        self.power_status = None
        self.resource_policy = None
        self.resource_policy_error = ""
        saved_policy = self._meta("resource_policy", {})
        if (isinstance(saved_policy, dict) and saved_policy.get("node_id") == self.config["node_id"]
                and saved_policy.get("hub_url") == self.config["hub_url"].rstrip("/")):
            try:
                self.resource_policy = node_policy.validate(saved_policy.get("value"))
            except (ValueError, TypeError, OverflowError) as error:
                self.resource_policy_error = str(error)[:1000]
        from .project_delivery import ProjectDelivery
        self.project_delivery = ProjectDelivery(self)
        for folder in ("runs", "repos", "worktrees", "upload_cache"):
            (self.root / folder).mkdir(exist_ok=True)
        for record in self.records(ACTIVE):
            if record["spec"]["backend"] == "demo":
                # A recorded PID is never authority to kill an unknown process.
                common.atomic_json(self._output(record) / "STOP", {"reason": "agent restarted"})
                self._save(record, state="interrupted", _timing_uncertain=True,
                           detail="Agent restarted; demo is not launched again automatically")
        from .result_delivery import ResultDelivery
        self.active_legacy_upload = None
        self.result_delivery = ResultDelivery(self)
        from .execution_transfer import ExecutionTransfer
        self.execution_transfer = ExecutionTransfer(self)
        from .storage import Maintenance
        self.maintenance = Maintenance(self)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if getattr(self, 'maintenance', None):
            self.maintenance.close()
        # Only a child created by this preparation thread is terminated here.
        with self.prep_mutex:
            process = self.prep_process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if self.preparation:
            self.preparation["thread"].join(timeout=6)
        if self.project_delivery and self.project_delivery.installing:
            # Installation only writes immutable project snapshots; finish it before
            # releasing agent.lock so another agent cannot install concurrently.
            self.project_delivery.installing["thread"].join()
        if self.execution_transfer:
            self.execution_transfer.close()
        if self.result_delivery:
            self.result_delivery.close()
        if self.db is not None:
            self.db.close()
        if os.name == "nt":
            import msvcrt
            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_UN)
        self.lock.close()

    def _meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set_meta(self, key, value):
        if self._meta(key) == value:
            return
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, json.dumps(value)))

    def records(self, states=None):
        if states is not None:
            selected = tuple(states)
            if not selected:
                return []
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT record FROM tasks WHERE json_extract(record,'$.state') IN (" + ','.join('?' for _ in selected) + ') ORDER BY id', selected)]
        return [json.loads(row[0]) for row in self.db.execute("SELECT record FROM tasks ORDER BY id")]

    def _save(self, record, *, _timing_end=None, _timing_uncertain=False, **changes):
        timestamp = common.now()
        timing = record.get("_timing")
        state = changes.get("state", record["state"])
        if timing is not None:
            previous = timing.get("last_observed_at")
            if previous is not None and timestamp < previous:
                timing["complete"] = False
            if record["state"] in TERMINAL and state not in TERMINAL:
                timing["finished_at"] = None
            segment = timing["segment_started_at"]
            if state == "running" and segment is None:
                timing["segment_started_at"] = timestamp
                if timing["started_at"] is None:
                    timing["started_at"] = timestamp
                    timing["first_attempt"] = record["attempt"]
            elif state != "running" and segment is not None:
                ended = _timing_end if _timing_end is not None else timestamp
                if _timing_uncertain:
                    # A restart/missing process cannot establish when it stopped.
                    ended = previous if previous is not None else segment
                if ended < segment:
                    timing["complete"] = False
                timing["elapsed_seconds"] += max(0.0, ended - segment)
                timing["segment_started_at"] = None
                timing["finished_at"] = None if _timing_uncertain else ended
            if _timing_uncertain:
                timing["complete"] = False
            timing["last_observed_at"] = timestamp
        record.update(changes)
        record["seq"] = record.get("seq", 0) + 1
        record["updated"] = timestamp
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO tasks VALUES (?,?)", (
                record["id"], json.dumps(record, ensure_ascii=False, allow_nan=False)))

    def _output(self, record):
        return common.safe_child(self.root / "runs", record["id"])

    def _exec(self, argv, timeout=20, check=True):
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", shell=False,
                      env=self._docker_environment() if argv[0] == 'docker' else None)
        if self.preparation and threading.current_thread() is self.preparation["thread"]:
            with self.prep_mutex:
                if self.closed or self.preparation["cancel"].is_set():
                    raise RuntimeError("Agent preparation canceled")
                process = subprocess.Popen(argv, **kwargs)
                self.prep_process = process
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            finally:
                with self.prep_mutex:
                    self.prep_process = None
            result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
            if self.preparation["cancel"].is_set():
                raise RuntimeError("Agent preparation canceled")
        else:
            result = subprocess.run(argv, timeout=timeout, **kwargs)
        if check and result.returncode:
            # Tokens are never command-line arguments; limit logs returned to Hub.
            detail = result.stderr.strip() or result.stdout.strip() or 'No error output'
            raise RuntimeError(f"{argv[0]} failed ({result.returncode}): {detail[-1500:]}")
        return result

    def _docker_environment(self):
        from .runtime import docker_environment
        endpoint = common.read_json(self.config_path.parent / 'setup-state.json', {}).get('docker_endpoint')
        environment = docker_environment(endpoint)
        if isinstance(endpoint, str) and endpoint.startswith('unix:///'):
            environment.pop('DOCKER_CONTEXT', None)
            environment['DOCKER_HOST'] = endpoint
        return environment

    def _sync_request(self, payload):
        from .pairing import validate_origin
        candidates = list(dict.fromkeys([self.config['hub_url'].rstrip('/'),
            *self._meta('hub_urls', self.config.get('hub_urls', []))]))
        failure = None
        for origin in candidates:
            try:
                origin = validate_origin(origin)
                timeout = min(10, self.config.get('sync_timeout', 10))
                token = self.config['token']
                cached = getattr(self, '_catalog_support', {})
                wire = payload
                supported = cached.get(origin, False)
                if not supported and node_catalog.needs_catalog(payload['snapshot']):
                    info = common.api_request(origin + '/api/node-info', token, timeout=timeout)
                    if 'node-catalog-v1' not in info.get('capabilities', []):
                        raise ValueError('Upgrade the Center to sync this installed template catalog')
                    supported = True
                if supported:
                    summary, data = node_catalog.split(payload['snapshot'])
                    wire = dict(payload, snapshot=summary)
                try:
                    response = common.api_request(origin + '/api/sync', token, wire, timeout=timeout)
                except urllib.error.HTTPError as error:
                    if supported or error.code not in (400, 413):
                        raise
                    # Retry with a catalog reference if the Center rejected the inline shape.
                    info = common.api_request(origin + '/api/node-info', token, timeout=timeout)
                    if 'node-catalog-v1' not in info.get('capabilities', []):
                        raise error
                    supported = True
                    summary, data = node_catalog.split(payload['snapshot'])
                    wire = dict(payload, snapshot=summary)
                    response = common.api_request(origin + '/api/sync', token, wire, timeout=timeout)
                if supported and response.get('catalog_needed') == summary['catalog_digest']:
                    node_catalog.upload(origin, token, summary['catalog_digest'], data, timeout)
                    response = common.api_request(origin + '/api/sync', token, wire, timeout=timeout)
                    if 'catalog_needed' in response:
                        raise ValueError('Center has not received the complete project catalog')
                cached[origin] = response.get('catalog_protocol') == 1
                self._catalog_support = cached
                endpoints = response.get('hub_urls', [])
                if not isinstance(endpoints, list) or len(endpoints) > 8:
                    raise ValueError('Invalid Center address list')
                endpoints = list(dict.fromkeys([origin, *map(validate_origin, endpoints), *candidates]))[:8]
                self.config['hub_url'] = origin
                self._set_meta('hub_urls', endpoints)
                return response
            except (OSError, ValueError, RuntimeError, TimeoutError) as error:
                failure = error
        raise failure or RuntimeError('No Center address available')

    def snapshot(self, *, reuse_hardware=False, heartbeat=False):
        # Re-read counters even when reusing GPU inventory. Only containers
        # whose ownership was verified this tick may offset their reservation.
        resident = {}
        for gpu, identity, budget in getattr(self, "_running_containers", {}).values():
            measured = min(budget, _container_anon_mb(identity))
            resident[gpu] = resident.get(gpu, 0) + measured
        policy = copy.deepcopy(self.config.get("policy", {}))
        if self.mode == "drain":
            policy["run_enabled"] = False
        profiles = {name: item["image"] for name, item in self.config.get("profiles", {}).items()
                    if item.get("verified") is True and isinstance(item.get("image"), str)}
        result = {"allow_demo": bool(self.config.get("allow_demo", False)),
                  "policy": policy, "tags": self.config.get("tags", []),
                  "allowed_repos": self.config.get("allowed_repos", []),
                  "profiles": profiles, "assets": [], "gpus": [],
                  "task_templates": self.config.get("task_templates", []),
                  "free_ram_mb": _free_ram_mb(),
                  "disk_free_mb": shutil.disk_usage(self.root).free // (1024 * 1024),
                  "cpu_count": os.cpu_count(), "local_time": time.strftime("%H:%M"),
                  "platform": sys.platform, "docker_available": False, "node_mode": self.mode}
        result["capabilities"] = ["scheduler-v2", "project-delete-v1", node_policy.CAPABILITY,
                                  compute_policy.CAPABILITY, compute_policy.CONTROL_CAPABILITY,
                                  "execution-state-v1"] + (["project-bundle-v1"] if sys.platform == "linux" else [])
        from . import __version__
        from . import result_protocol, result_delivery
        result["agent_version"] = __version__
        if hasattr(self, 'program_cleanup'):
            result['program_cleanup'] = dict(self.program_cleanup)
        if sys.platform == 'linux':
            try:
                if 'microsoft' in Path('/proc/sys/kernel/osrelease').read_text().lower():
                    result['runtime_host'] = 'windows'
            except OSError:
                pass
        from .runtime_observation import CAPABILITY as RUNTIME_CAPABILITY
        result["capabilities"].append(RUNTIME_CAPABILITY)
        from .python_stack_observation import CAPABILITY as STACK_CAPABILITY
        result["capabilities"].append(STACK_CAPABILITY)
        result["capabilities"] += [result_protocol.CAPABILITY, result_protocol.EVIDENCE_CAPABILITY, result_protocol.MIGRATION_CAPABILITY]
        if sys.platform == "linux":
            result["capabilities"] += [execution_lease.CAPABILITY, execution_lease.RESTART_CAPABILITY, profile_checkpoint.CAPABILITY]
        cpus = os.cpu_count()
        if hasattr(os, "sched_getaffinity"):
            try:
                cpus = min(cpus, len(os.sched_getaffinity(0))) if cpus else len(os.sched_getaffinity(0))
            except OSError:
                pass
        result["resource_policy_limits"] = {"cpu_budget": cpus, "ram_budget_mb": _total_ram_mb()}
        desired = getattr(self, "resource_policy", None)
        result["resource_policy_revision"] = desired["revision"] if desired else 0
        result["resource_policy_error"] = getattr(self, "resource_policy_error", "")
        update = inspect_update_state(self.db) if hasattr(self, "db") else None
        result["pending_uploads"] = update["pending_uploads"] if update else None
        result["delivery"] = result_delivery.telemetry(self.db, getattr(self, "active_legacy_upload", None)) if hasattr(self, "db") else None
        if hasattr(self, "execution_transfer"):
            from .execution_transfer import telemetry
            result["execution_delivery"] = telemetry(self.db)
        # The controller must not infer a finished archive from a terminal job
        # report: output scanning and uploads happen later in the same tick.
        result["update_quiescent"] = (update["ready_for_update"]
                                      and self.preparation is None
                                      and not self.project_delivery.installing) if hasattr(self, "db") else None
        for name, value in self.config.get("assets", {}).items():
            path = Path(value)
            if path.is_absolute() and path.exists():
                result["assets"].append(name)
        # Windows host execution is intentionally demo-only.
        if sys.platform != "linux":
            return self._apply_compute(node_policy.apply(result, desired))
        try:
            cached = getattr(self, '_hardware_sample', None)
            max_age = 15 if heartbeat and update and not update["active_jobs"] else 2
            if not reuse_hardware or not cached or time.monotonic() - cached[0] > max_age:
                self._hardware_sample = None
                self._exec(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=8)
                query = self._exec(["nvidia-smi", "--query-gpu=uuid,name,memory.total,memory.free,utilization.gpu",
                                    "--format=csv,noheader,nounits"], timeout=8)
                cached = self._hardware_sample = (time.monotonic(), query.stdout)
            result["docker_available"] = True
            for row in csv.reader(io.StringIO(cached[1])):
                if len(row) not in (4, 5):
                    continue
                gpu_uuid, name, total, free = [value.strip() for value in row[:4]]
                utilization = row[4].strip() if len(row) == 5 else ""
                configured = self.config.get("gpu_policy", {}).get(gpu_uuid)
                if not isinstance(configured, dict):
                    continue
                try:
                    total_mb, free_mb = int(total), int(free)
                except ValueError:
                    continue
                if not 0 <= free_mb <= total_mb or total_mb <= 0:
                    continue
                gpu_profiles = [key for key in profiles if any(
                    pattern.casefold() in name.casefold()
                    for pattern in self.config["profiles"][key].get("gpu_name_patterns", [])
                    if isinstance(pattern, str) and pattern)]
                result["gpus"].append({"uuid": gpu_uuid, "name": name, "total_mb": total_mb,
                    "utilization_pct": int(utilization) if utilization.isdecimal() else None,
                    "sample_age_seconds": round(time.monotonic() - cached[0], 2),
                    "active": gpu_uuid in resident,
                    "active_ram_mb": resident.get(gpu_uuid, 0),
                    "free_mb": free_mb, "reserve_mb": configured.get("reserve_mb", 2048),
                    "max_jobs": configured.get("max_jobs", 1), "profiles": gpu_profiles,
                    "local_enabled": (isinstance(configured.get("max_jobs", 1), int)
                        and not isinstance(configured.get("max_jobs", 1), bool)
                        and configured.get("max_jobs", 1) > 0 and bool(gpu_profiles))})
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            # A failed query never means that all VRAM is available.
            result["gpus"] = []
        return self._apply_compute(node_policy.apply(result, desired))

    def _apply_compute(self, snapshot):
        remote = getattr(self, "compute_policy", None) or compute_policy.validate({})
        try:
            local = common.read_json(self.config_path.parent / "compute-override.json", self.config.get("compute_policy", {}))
            local = compute_policy.validate(local)
        except (OSError, ValueError, TypeError, OverflowError):
            local = compute_policy.validate({"mode": "release", "reason": "本地可用策略无效，请检查配置"})
        if (remote.get("require_ac") or local.get("require_ac")) and common.now() - getattr(self, "power_checked", 0) > 5:
            self.power_status = compute_policy.ac_power()
            self.power_checked = common.now()
        snapshot["ac_power"] = getattr(self, "power_status", None)
        snapshot["local_compute_policy"] = local
        snapshot["compute_policy_revision"] = remote["revision"]
        result = compute_policy.apply(snapshot, remote)
        receipt = self._meta("compute_control", None) if hasattr(self, "db") else None
        if receipt:
            result["compute_control"] = receipt
        self.last_availability = result["availability"]
        return result

    def _availability_tick(self, snapshot):
        from .compute_control import observe
        availability = snapshot.get("availability", {})
        if availability.get("stopping"):
            self._cancel_preparation()
            for record in self.records(ACTIVE | {"assigned", "preparing", "ready"}):
                if record.get("execution_retired"):
                    continue
                reason = availability.get("reason", "停止本机实验")
                if availability.get("release_resources") and not record.get("resource_release"):
                    self._save(record, resource_release=reason)
                if record["state"] in ACTIVE:
                    if record.get("stop_at") is None:
                        self._command(record, "stop", record.get("command_ack", 0))
                else:
                    self._save(record, state="paused", execution_stopped=True,
                               detail=("已归还未启动任务：" if availability.get("release_resources") else "已停止未启动任务：") + reason)
        receipt = observe(self, availability)
        self._set_meta("compute_control", receipt)
        self.last_compute_control = snapshot["compute_control"] = receipt

    def _cancel_preparation(self):
        """Cancel only our own preparation child; completion is checked separately."""
        if not self.preparation:
            return
        with self.prep_mutex:
            self.preparation["cancel"].set()
            process = self.prep_process
            if process is not None and process.poll() is None:
                process.terminate()

    def _accept_resource_policy(self, value, snapshot):
        if value is None:
            return
        desired = node_policy.validate(value)
        previous = self.resource_policy
        revision = previous["revision"] if previous else 0
        if desired["revision"] < revision:
            return  # Delayed responses cannot roll back an accepted preference.
        if desired["revision"] == revision:
            if desired != previous:
                raise ValueError("Resource policy changed without a new revision")
            return
        desired = node_policy.validate_for_worker(desired, snapshot)
        # Persist before advertising the acknowledgment. A lost response or a
        # restart reuses this overlay without rewriting node.ready.json.
        self._set_meta("resource_policy", {"node_id": self.config["node_id"],
                       "hub_url": self.config["hub_url"].rstrip("/"), "value": desired})
        self.resource_policy = desired
        self.resource_policy_error = ""

    def _report(self, record):
        from .runtime_observation import validate as validate_runtime
        report = {key: record.get(key, default) for key, default in (
            ("id", None), ("seq", 0), ("state", "assigned"), ("detail", ""),
            ("attempt", 1), ("metrics", {}), ("command_ack", 0), ("log_tail", ""))}
        from .execution_transfer import describe
        report["generation"] = record.get("generation", 1)
        report["execution_state"] = describe(self, record)
        if record["state"] == "interrupted" and record.get("resume_after_reboot"):
            report["resume_after_reboot"] = True
        if record["state"] == "interrupted" and record.get("reboot_interrupted"):
            report["reboot_interrupted"] = True
        if record["state"] == "interrupted" and record.get("lease_lost"):
            report["lease_lost"] = True
        if (record.get("runtime") or {}).get("attempt") == record["attempt"]:
            report["runtime"] = validate_runtime(record["runtime"], record["attempt"])
        # The server limit is bytes, not characters (Chinese logs can use 3 bytes/character).
        report["log_tail"] = report["log_tail"].encode("utf-8")[-16000:].decode("utf-8", errors="ignore")
        timing = record.get("_timing")
        if timing is not None:
            timestamp = common.now()
            segment = timing["segment_started_at"]
            report["timing"] = {
                "started_at": timing["started_at"], "finished_at": timing["finished_at"],
                "elapsed_seconds": timing["elapsed_seconds"] +
                    (max(0.0, timestamp - segment) if segment is not None else 0.0),
                "observed_at": timestamp,
                "complete": timing["complete"] and
                    (timing["last_observed_at"] is None or timestamp >= timing["last_observed_at"]),
            }
        return report

    def _sync(self, snapshot):
        active = self.records(ACTIVE)
        snapshot["ram_admission_mb"] = scheduler.ram_headroom(snapshot, active)
        # Timing advances even when a workload has not emitted fresh metrics.
        # Persist a fresh sequence so the Hub can accept each duration sample.
        for record in active:
            if record["state"] != "running":
                continue
            if record["spec"]["backend"] == "docker" and self._previous_boot(record):
                continue  # Keep the last live observation while the rebooted engine is unavailable.
            if "_timing" in record:
                self._save(record)
        confirmed = dict(self.db.execute("SELECT job_id,seq FROM report_acks"))
        pending = [json.loads(row[0]) for row in self.db.execute(
            "SELECT t.record FROM tasks t LEFT JOIN report_acks a ON a.job_id=t.id "
            "WHERE COALESCE(json_extract(t.record,'$.execution_retired'),0)=0 "
            "AND json_extract(t.record,'$.seq')>COALESCE(a.seq,0) "
            "ORDER BY COALESCE(json_extract(t.record,'$.updated'),0),t.id LIMIT 500")]
        # Older unsent reports are drained before newly updated active jobs.
        pending.sort(key=lambda record: (record.get("updated", 0), record["id"]))
        payload = {"node_id": self.config["node_id"], "snapshot": snapshot, "reports": [],
                   "project_reports": self.project_delivery.reports()}
        # Size reports against the catalog reference on upgraded Centers.
        wire_snapshot = snapshot
        cached = getattr(self, '_catalog_support', {}).get(self.config['hub_url'].rstrip('/'))
        if cached:
            wire_snapshot = {k: v for k, v in snapshot.items() if k not in node_catalog.FIELDS}
            wire_snapshot['catalog_digest'] = '0' * 64
        body_bytes = len(json.dumps(dict(payload, snapshot=wire_snapshot), allow_nan=False).encode("utf-8"))
        for record in pending:
            report = self._report(record)
            report_bytes = len(json.dumps(report, allow_nan=False).encode("utf-8")) + 2
            # Leave room beneath the Hub's 2 MiB request limit, including escaped Unicode.
            if len(payload["reports"]) >= 500 or body_bytes + report_bytes > 1536 * 1024:
                break
            payload["reports"].append(report)
            body_bytes += report_bytes
        try:
            pending_grants = execution_lease.challenges(self) if sys.platform == "linux" else {}
            if pending_grants:
                payload["lease_requests"] = {key: [record.get("generation", 1), record["attempt"]]
                                             for key, (record, nonce) in pending_grants.items()}
            response = self._sync_request(payload)
            self.online = True
            if isinstance(response.get("controller_agent"), dict):
                self._set_meta("controller_agent", response["controller_agent"])
            self.last_error = None
            self.mode = response.get("mode", self.mode)
            self._set_meta("hub_mode", self.mode)
            if "compute_policy" in response:
                self.compute_policy = compute_policy.validate(response["compute_policy"]) if response["compute_policy"] else None
                self._set_meta("compute_policy", {"node_id": self.config["node_id"], "value": self.compute_policy})
            if response.get("execution_protocol") == 1:
                self._set_meta("execution_protocol", 1)
                self.execution_transfer.native_backups = response.get("native_checkpoint_backups") is True
            try:
                self._accept_resource_policy(response.get("resource_policy"), snapshot)
            except (ValueError, TypeError, OverflowError) as error:
                # Changed local authorization or unavailable GPU telemetry must
                # not interrupt ordinary reports, commands, or artifact sync.
                self.resource_policy_error = str(error)[:1000]
            self.project_delivery.accept(response.get("project_deployments", []))
            sent = {report["id"]: report["seq"] for report in payload["reports"]}
            with self.db:
                for job_id, seq in response.get("ack", {}).items():
                    if job_id not in sent or isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                        continue
                    # Never acknowledge an update that this request did not carry.
                    acknowledged = min(seq, sent[job_id])
                    if acknowledged > confirmed.get(job_id, 0):
                        self.db.execute("INSERT INTO report_acks(job_id,seq) VALUES (?,?) "
                            "ON CONFLICT(job_id) DO UPDATE SET seq=MAX(seq,excluded.seq)", (job_id, acknowledged))
            requested = {item.get('id') for item in response.get('retired', []) + response.get('jobs', []) if isinstance(item.get('id'), str)}
            existing = {}
            for identity in requested:
                row = self.db.execute('SELECT record FROM tasks WHERE id=?', (identity,)).fetchone()
                if row:
                    existing[identity] = json.loads(row[0])
            for retired in response.get("retired", []):
                record = existing.get(retired.get("id"))
                if getattr(self, 'maintenance', None) and self.maintenance.cleaning and record and record['state'] == 'succeeded':
                    continue
                if record and record.get("generation", 1) <= retired.get("generation", 0):
                    if record["state"] in ACTIVE:
                        if record.get("stop_at") is None:
                            self._command(record, "stop", record.get("command_ack", 0))
                    elif not record.get("execution_retired") or (
                            retired.get("finished") and not record.get("execution_finished")):
                        self._save(record, execution_retired=True, execution_finished=bool(retired.get("finished")))
            for job in response.get("jobs", []):
                if not re.fullmatch(r"[0-9a-f]{32}", str(job.get("id", ""))):
                    continue
                execution_lease.deliver(self, job, pending_grants)
                record = existing.get(job["id"])
                if getattr(self, 'maintenance', None) and self.maintenance.cleaning and record and record['state'] == 'succeeded':
                    continue  # Defer new generations until their old workspace is archived.
                generation = job.get("generation", 1)
                new_generation = record is not None and generation > record.get("generation", 1)
                if new_generation and record["state"] in ACTIVE:
                    raise ValueError("Waiting for the previous local execution to stop before accepting its new generation")
                if record is None or new_generation:
                    spec = common.validate_task(job["spec"])
                    if "result_delivery" not in job["spec"]:
                        spec["result_delivery"]["mode"] = "legacy"
                    record = {"id": job["id"], "spec": spec, "state": "assigned", "attempt": job.get("attempt", 1),
                              "generation": generation, "resume_checkpoint": job.get("resume_checkpoint"),
                              "resume_from_checkpoint": bool(job.get("resume_checkpoint")),
                              "seq": 0, "command_ack": 0, "prepared": False, "metrics": {},
                              "_timing": _new_timing()}
                    if generation > 1:
                        previous_timing = job.get("timing") or {}
                        record["_timing"].update(started_at=previous_timing.get("started_at"),
                            elapsed_seconds=previous_timing.get("elapsed_seconds", 0), complete=previous_timing.get("complete", False))
                    output = self._output(record)
                    output.mkdir(parents=True, exist_ok=True)
                    (output / "STOP").unlink(missing_ok=True)
                    (output / "checkpoint.json").unlink(missing_ok=True)
                    with self.db:
                        self.db.execute("DELETE FROM report_acks WHERE job_id=?", (record["id"],))
                    self._save(record, detail="Persisted on assigned node")
                    existing[record["id"]] = record
                elif _comparable_spec(record["spec"]) != _comparable_spec(job["spec"]):
                    raise ValueError("Hub attempted to change immutable task specification")
                elif ((job.get("resume_checkpoint") or {}).get("adapter") == profile_checkpoint.CAPABILITY
                      and not record.get("resume_checkpoint") and not record.get("ever_started")
                      and record["state"] in ("assigned", "preparing", "ready")):
                    self._save(record, resume_checkpoint=job["resume_checkpoint"], resume_from_checkpoint=True)
                if job.get("command_id", 0) > record.get("command_ack", 0):
                    self._command(record, job.get("action"), job["command_id"])
            # Commands are polled even with no reports. Lost responses leave reports unacknowledged.
        except (OSError, ValueError, RuntimeError, TimeoutError) as error:
            self.online = False
            self.last_error = str(error)[:1000]

    def _checkpoint(self, record):
        try:
            manifest = common.read_json(self._output(record) / "checkpoint.json")
            if not isinstance(manifest, dict):
                return False
            checkpoint = common.safe_child(self._output(record), manifest["path"])
            return checkpoint.is_file() and common.sha256_file(checkpoint) == manifest["sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _command(self, record, action, command_id):
        if action in ("stop", "cancel"):
            if record["state"] in ACTIVE:
                common.atomic_json(self._output(record) / "STOP", {"action": action})
                self._save(record, stop_at=common.now(), stop_action=action,
                           command_ack=command_id, detail="Cooperative stop requested")
            elif record["state"] not in TERMINAL:
                self._save(record, state="canceled" if action == "cancel" else "paused",
                           command_ack=command_id, detail="Stopped before execution")
            elif action == "cancel" and record["state"] not in {"succeeded", "canceled"}:
                self._save(record, state="canceled", command_ack=command_id, detail="Task canceled; retained outputs remain archived")
            elif action == "stop" and record.get("resume_after_reboot"):
                self._save(record, command_ack=command_id, resume_after_reboot=False,
                           detail="节点重启后收到停止命令，已保留检查点")
            else:
                self._save(record, command_ack=command_id)
        elif action == "resume" and record["state"] in TERMINAL - {"succeeded", "canceled"}:
            if record["spec"].get("resume_supported") is False:
                self._save(record, command_ack=command_id,
                    detail="Resume unavailable: this algorithm has no configured native resume; submit a new experiment")
                return
            if record["spec"]["backend"] == "demo" and _pid_alive(record.get("worker_pid")):
                # Do not acknowledge yet: safe to retry after the old process exits.
                self._save(record, detail="Waiting for previous demo process to exit before resume")
                return
            if record["spec"]["backend"] == "docker" and record.get("container_name"):
                try:
                    old = self._inspect(record)
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    self._save(record, detail="Cannot verify previous container stopped: " + str(error)[:500])
                    return
                if old and (old["State"].get("Running") or old["State"].get("Restarting")):
                    self._save(record, detail="Previous container still running; resume is waiting, no second attempt started")
                    return
            valid_checkpoint = self._checkpoint(record)
            if (record.get("ever_started") or record.get("resume_after_reboot")) and not valid_checkpoint:
                self._save(record, command_ack=command_id,
                    detail="Resume refused: previous execution has no verified checkpoint; submit a new task to start afresh")
                return
            output = self._output(record)
            (output / "STOP").unlink(missing_ok=True)
            self._save(record, state="ready" if record.get("prepared") else "assigned",
                attempt=record["attempt"] + 1, command_ack=command_id, stop_at=None,
                stop_action=None, container_name=None, worker_pid=None, gpu_uuid=None,
                execution_stopped=False, resource_release=None,
                reboot_interrupted=False, resume_after_reboot=False, lease_lost=False,
                environment=None, archive_scanned=False, resume_from_checkpoint=valid_checkpoint,
                detail="Resume accepted; checkpoint will be validated by algorithm")
        else:
            self._save(record, command_ack=command_id, detail="Command has no effect in current state")

    def _prepare(self, record, snapshot):
        if self.preparation is not None:
            return
        spec = record["spec"]
        if spec["backend"] == "demo" and not self.config.get("allow_demo", False):
            raise ValueError("Demo execution is disabled on this node")
        if spec["backend"] == "docker":
            if sys.platform != "linux":
                raise ValueError("Docker tasks must run inside WSL2 or Ubuntu, not native Windows")
            if spec["source"]["repo"] not in self.config.get("allowed_repos", []):
                raise ValueError("Repository is absent from node allowed_repos")
            if not snapshot.get("docker_available"):
                return
            if not self.online:
                return
        self._save(record, state="preparing", detail="Preparing fixed source, image and assets")
        if spec["backend"] == "demo":
            environments = self._prepare_inputs(record, snapshot)
            self._save(record, state="ready", prepared=True, cached_environments=environments,
                       detail="Built-in demo ready")
            return
        preparation = {"id": record["id"], "done": threading.Event(), "cancel": threading.Event()}

        def prepare():
            try:
                preparation["environments"] = self._prepare_inputs(copy.deepcopy(record), snapshot)
            except Exception as error:
                preparation["error"] = str(error)[:1000]
            finally:
                preparation["done"].set()

        preparation["thread"] = threading.Thread(target=prepare, name="expman-prepare", daemon=True)
        self.preparation = preparation
        preparation["thread"].start()

    def _poll_preparation(self):
        preparation = self.preparation
        if not preparation or not preparation["done"].is_set():
            return
        self.preparation = None
        record = next(item for item in self.records() if item["id"] == preparation["id"])
        if preparation["cancel"].is_set():
            if record["state"] == "preparing":
                self._save(record, state="assigned", detail="Preparation canceled; inputs retained")
        elif "error" in preparation:
            if record["state"] == "preparing":
                self._save(record, state="failed", detail="Preparation failed: " + preparation["error"])
        else:
            self._save(record, state="ready" if record["state"] == "preparing" else record["state"],
                prepared=True, cached_environments=preparation["environments"], archive_scanned=False,
                detail="Inputs cached; task can start while Hub is offline")

    def _prepare_inputs(self, record, snapshot):
        spec = record["spec"]
        output = self._output(record)
        output.mkdir(parents=True, exist_ok=True)
        common.atomic_json(output / "params.json", spec["params"])
        common.atomic_json(output / "task.json", {"id": record["id"], "spec": spec})
        for asset in spec["assets"]:
            if asset not in snapshot["assets"]:
                raise ValueError(f"Required asset is missing: {asset}")
        environments = []
        if spec["backend"] == "docker":
            repo, commit = spec["source"]["repo"], spec["source"]["commit"]
            cache = self.root / "repos" / hashlib.sha256(repo.encode()).hexdigest()
            if not cache.exists():
                self._exec(["git", "clone", "--mirror", "--", repo, str(cache)], timeout=600)
            exists = self._exec(["git", "-C", str(cache), "cat-file", "-e", commit + "^{commit}"], check=False)
            if exists.returncode:
                self._exec(["git", "-C", str(cache), "fetch", "origin"], timeout=600)
            actual = self._exec(["git", "-C", str(cache), "rev-parse", "--verify", commit + "^{commit}"]).stdout.strip()
            if actual.lower() != commit:
                raise ValueError("Git commit verification failed")
            checkout = self.root / "worktrees" / record["id"]
            if not checkout.exists():
                self._exec(["git", "-C", str(cache), "worktree", "add", "--detach", str(checkout), commit], timeout=120)
            self._verify_checkout(checkout, commit)
            available = {name for gpu in snapshot["gpus"] for name in gpu["profiles"]}
            for environment in spec["environments"]:
                if environment["profile"] not in available or snapshot["profiles"].get(environment["profile"]) != environment["image"]:
                    continue
                cached = self._exec(["docker", "image", "inspect", environment["image"]], check=False)
                if cached.returncode:
                    self._exec(["docker", "pull", environment["image"]], timeout=1800)
                image_info = json.loads(self._exec(["docker", "image", "inspect", environment["image"]]).stdout)[0]
                environments.append({**environment, "image_id": image_info["Id"]})
            if not environments:
                raise ValueError("No explicitly verified environment matches an allowed GPU")
        return environments

    def _verify_checkout(self, checkout, commit):
        actual = self._exec(["git", "-C", str(checkout), "rev-parse", "HEAD"]).stdout.strip()
        dirty = self._exec(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"]).stdout.strip()
        if actual.lower() != commit or dirty:
            raise ValueError("Cached source was changed; refusing to run a different experiment")

    def _environment(self, record):
        output = self._output(record)
        return {"EXPERIMENT_OUTPUT": str(output), "EXPERIMENT_PARAMS": str(output / "params.json"),
                "EXPERIMENT_RESUME": "1" if record.get("resume_from_checkpoint") else "0",
                "EXPERIMENT_AGENT_PID": str(os.getpid()), "EXPERIMENT_ATTEMPT": str(record["attempt"])}

    def _start(self, record, choice, stop_requested=None):
        spec, output = record["spec"], self._output(record)
        if record.get("execution_retired"):
            return
        if spec.get("planning", {}).get("lease_seconds") and not self.online:
            return
        adapter_dir = None
        if (record.get("resume_checkpoint") or {}).get("adapter"):
            from .execution_transfer import prepare_adapter
            adapter_dir = prepare_adapter(self.root, record)
            if adapter_dir is None:
                return
        elif record.get("resume_checkpoint") and not record.get("checkpoint_restored"):
            marker = output / (".execution-resume-" + str(record["generation"]) + ".json")
            if common.read_json(marker) != record["resume_checkpoint"]:
                return
            if not self._checkpoint(record):
                raise ValueError("Restored execution checkpoint failed verification")
            self._save(record, checkpoint_restored=True)
        if stop_requested is not None and stop_requested():
            return
        if spec["backend"] == "docker" and sys.platform != "linux":
            raise ValueError("Docker tasks must run inside WSL2 or Ubuntu, not native Windows")
        # An upgraded node can measure future attempts, but cannot invent history.
        record.setdefault("_timing", _new_timing(complete=False))
        # Intent is durable before a create/spawn side effect.
        self._save(record, state="starting", gpu_uuid=choice["gpu_uuid"], environment=choice["environment"],
                   execution_stopped=False, execution_boot_id=self.boot_id,
                   container_name=f"expman-{record['id']}-{record['attempt']}", detail="Start intent persisted")
        execution = {"node_id": self.config["node_id"], "job_id": record["id"], "attempt": record["attempt"],
                     "gpu_uuid": choice["gpu_uuid"], "environment": choice["environment"],
                     "source": spec["source"], "prepared_at": common.now(),
                     "resume_from_checkpoint": bool(record.get("resume_from_checkpoint"))}
        if spec["backend"] == "demo":
            environment = dict(os.environ)
            environment.update(self._environment(record))
            package_root = str(Path(__file__).resolve().parent.parent)
            environment["PYTHONPATH"] = package_root + os.pathsep + environment.get("PYTHONPATH", "")
            common.atomic_json(output / f"execution-attempt-{record['attempt']}.json", execution)
            if stop_requested is not None and stop_requested():
                self._save(record, state="ready", container_name=None, detail="Start deferred for application exit")
                return
            self._save(record, ever_started=True)
            with open(output / f"attempt-{record['attempt']}.log", "ab") as log:
                process = subprocess.Popen([sys.executable, "-m", "expman.demo_workload"],
                    cwd=package_root, env=environment, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, shell=False)
            self.processes[record["id"]] = process
            self._save(record, state="running", worker_pid=process.pid, detail="Built-in CPU demonstration running")
            return
        environment = choice["environment"]
        cached = next((item for item in record.get("cached_environments", [])
                       if item["image"] == environment["image"] and item["profile"] == environment["profile"]), None)
        if cached is None:
            raise ValueError("Chosen image was not prepared")
        current = json.loads(self._exec(["docker", "image", "inspect", environment["image"]]).stdout)[0]
        if current["Id"] != cached["image_id"]:
            raise ValueError("Cached image identity changed")
        execution["image_id"] = current["Id"]
        if adapter_dir:
            execution["profile_checkpoint"] = record["resume_checkpoint"]
        # Match the owner of params/checkpoints/assets on Linux bind mounts.
        # Root without DAC_OVERRIDE cannot access another user's private files.
        container_user = f"{os.getuid()}:{os.getgid()}"
        execution["container_user"] = container_user
        # WSL may expose every GPU despite Docker's device request. Select the
        # assigned physical UUID in CUDA too; logical device 0 is then this GPU.
        execution["cuda_visible_devices"] = choice["gpu_uuid"]
        reserve = ("vram_margin_mb" in choice and
                   re.fullmatch(r"python(?:3(?:\.\d+)?)?", spec["command"][0].rsplit("/", 1)[-1]) is not None)
        if reserve:
            execution["vram_request_mb"] = spec["resources"]["gpu_memory_mb"]
        common.atomic_json(output / f"execution-attempt-{record['attempt']}.json", execution)
        checkout = self.root / "worktrees" / record["id"]
        self._verify_checkout(checkout, spec["source"]["commit"])
        mounts = [(checkout, "/workspace/code", True), (output, "/workspace/run", False)]
        assets = {}
        for asset in spec["assets"]:
            source = Path(self.config["assets"][asset])
            if not source.is_absolute() or not source.exists():
                raise ValueError(f"Asset disappeared: {asset}")
            mounts.append((source, "/assets/" + asset, True))
            assets[asset] = "/assets/" + asset
        argv = ["docker", "create", "--name", record["container_name"], "--restart=no", "--pull=never",
                "--log-driver", "local", "--log-opt", "max-size=10m", "--log-opt", "max-file=3",
                "--label", "expman.job=" + record["id"], "--label", "expman.node=" + self.config["node_id"],
                "--gpus", "device=" + choice["gpu_uuid"], "--cpus", str(spec["resources"]["cpu"]),
                "--memory", str(spec["resources"]["ram_mb"]) + "m", "--network", "none",
                "--user", container_user, "--read-only", "--cap-drop=ALL", "--security-opt", "no-new-privileges",
                "--tmpfs", "/tmp:rw,nosuid,size=512m", "--workdir", "/workspace/code"]
        command = spec["command"]
        if reserve:
            # Use the same interpreter as the training code. The lease guard
            # runs with -I -S and the outer project harness skips this hook.
            from importlib import resources
            folder = execution_lease.directory(self, record) / "grants"
            folder.mkdir(parents=True, exist_ok=True)
            hook = folder / "sitecustomize.py"
            hook.write_bytes(resources.files("expman").joinpath("gpu_reservation.py").read_bytes())
            mounts.append((hook, "/exlab-vram/sitecustomize.py", True))
            image_env = current.get("Config", {}).get("Env") or []
            path = next((v.split("=", 1)[1] for v in image_env if v.startswith("PYTHONPATH=")), "")
            argv += ["--env", "PYTHONPATH=/exlab-vram" + (":" + path if path else ""),
                     "--env", "EXLAB_VRAM_MB=" + str(execution["vram_request_mb"]),
                     "--env", "EXLAB_VRAM_MARGIN_MB=" + str(choice["vram_margin_mb"])]
        if adapter_dir:
            mounts.append((adapter_dir, "/exlab-restore", True))
            command = [command[0], "/exlab-restore/harness.py", *command[2:]]
            argv += ["--env", "EXLAB_PROFILE_RESTORE=1"]
        if spec.get("planning", {}).get("lease_seconds"):
            guard_mounts, command = execution_lease.prepare(self, record, current, command)
            mounts.extend(guard_mounts)
            argv += ["--entrypoint", "python3"]
        for source, destination, readonly in mounts:
            if "," in str(source):
                raise ValueError("Docker bind paths must not contain commas")
            value = f"type=bind,src={source},dst={destination}" + (",readonly" if readonly else "")
            argv += ["--mount", value]
        for key, value in {"EXPERIMENT_OUTPUT": "/workspace/run", "EXPERIMENT_PARAMS": "/workspace/run/params.json",
                           "EXPERIMENT_ASSETS": json.dumps(assets), "EXPERIMENT_RESUME": "1" if record.get("resume_from_checkpoint") else "0",
                           "EXPERIMENT_ATTEMPT": str(record["attempt"]), "PYTHONDONTWRITEBYTECODE": "1",
                           "CUDA_VISIBLE_DEVICES": choice["gpu_uuid"]}.items():
            argv += ["--env", key + "=" + value]
        argv += [environment["image"], *command]
        if stop_requested is not None and stop_requested():
            self._save(record, state="ready", container_name=None, detail="Start deferred for application exit")
            return
        self._exec(argv, timeout=60)
        if adapter_dir:
            self._save(record, checkpoint_restored=True)
        if stop_requested is not None and stop_requested():
            return  # Keep the owned, unstarted container for recovery on next launch.
        self._save(record, ever_started=True)
        self._exec(["docker", "start", record["container_name"]], timeout=60)
        self._save(record, state="running", detail="Docker container running")

    def _inspect(self, record):
        inspected = self._exec(["docker", "inspect", record["container_name"]], check=False)
        if inspected.returncode:
            # Daemon unavailable is not evidence that the container vanished.
            self._exec(["docker", "info", "--format", "{{.ServerVersion}}"])
            # CLI versions vary the error prefix, capitalization and object type.
            # Accept only a missing container/object with the exact requested name.
            missing = re.fullmatch(
                r"(?:error(?::| response from daemon:)\s*)?no such (?:object|container):\s*(.+)",
                inspected.stderr.strip(), flags=re.IGNORECASE)
            if missing and missing[1] == record["container_name"]:
                return None
            raise RuntimeError(inspected.stderr[-500:])
        container = json.loads(inspected.stdout)[0]
        labels = container.get("Config", {}).get("Labels", {}) or {}
        if labels.get("expman.job") != record["id"] or labels.get("expman.node") != self.config["node_id"]:
            raise ValueError("Container ownership labels do not match; refusing to control it")
        return container

    def _finish(self, record, exit_code, finished_at=None, *, timing_uncertain=False):
        action = record.get("stop_action")
        if action == "cancel":
            state = "canceled"
        elif action == "stop" or (self._output(record) / "STOP").exists():
            state = "paused" if self._checkpoint(record) else "interrupted"
        elif (record["spec"].get("planning", {}).get("lease_seconds") and exit_code == 75
              and (execution_lease.directory(self, record) / "watch" / "expired").is_file()):
            self._save(record, state="interrupted", execution_stopped=True, lease_lost=True,
                       exit_code=exit_code, archive_scanned=False, _timing_end=finished_at,
                       detail="容器执行租约到期，训练已停止")
            return
        else:
            state = "succeeded" if exit_code == 0 else "failed"
        detail = f"Process exited with code {exit_code}" if exit_code is not None else "Container missing after node reboot"
        self._save(record, state=state, exit_code=exit_code, archive_scanned=False, _timing_end=finished_at,
                   execution_stopped=True, _timing_uncertain=timing_uncertain,
                   detail=detail + ("; checkpoint verified" if state == "paused" else ""))

    def _docker_timing(self, record, state):
        """Recover the current attempt from Docker, including an unobserved exit."""
        started = _docker_timestamp(state.get("StartedAt"))
        finished = _docker_timestamp(state.get("FinishedAt"))
        if started is None:
            return finished
        timing = record.setdefault("_timing", _new_timing(complete=False))
        timing["segment_started_at"] = started
        if timing["started_at"] is None or timing.get("first_attempt") == record["attempt"]:
            timing["started_at"] = started
            timing["first_attempt"] = record["attempt"]
        return finished

    def _reconcile(self, record, stop_requested=None):
        if record["state"] not in ACTIVE:
            return
        timeout = float(self.config.get("stop_grace_seconds", 60))
        overdue = record.get("stop_at") is not None and common.now() - record["stop_at"] >= timeout
        if record["spec"]["backend"] == "demo":
            process = self.processes.get(record["id"])
            if process is None:
                self._save(record, state="interrupted", _timing_uncertain=True,
                           detail="Demo process handle unavailable; not relaunched")
                return
            code = process.poll()
            if code is None and overdue:
                process.terminate()
                try:
                    code = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    code = process.wait(timeout=5)
            if code is not None:
                self.processes.pop(record["id"], None)
                self._finish(record, code)
            return
        container = self._inspect(record)
        previous_boot = self._previous_boot(record)
        if container is None:
            if previous_boot:
                self._reboot_exit(record)
                return
            self._save(record, state="interrupted", _timing_uncertain=True,
                       detail="Container missing; explicit resume required, no duplicate launch")
            return
        state = container["State"]
        finished_at = self._docker_timing(record, state)
        if previous_boot and state.get("Status") == "created" and record["state"] == "running":
            self._reboot_exit(record)
            return
        if state.get("Status") == "created" and record["state"] == "starting":
            if record.get("stop_at"):
                self._finish(record, 143)
                return
            fresh = self.snapshot()
            fresh["gpus"] = [gpu for gpu in fresh["gpus"] if gpu["uuid"] == record.get("gpu_uuid")]
            active = [{"spec": item["spec"], "gpu_uuid": item.get("gpu_uuid")} for item in self.records()
                      if item["state"] in ACTIVE and item["id"] != record["id"]]
            admission_spec = copy.deepcopy(record["spec"])
            admission_spec["environments"] = [record["environment"]] if record.get("environment") else []
            choice = scheduler.select_device(admission_spec, fresh, active)
            if choice is None:
                return  # A recovered container is still subject to current admission policy.
            if stop_requested is not None and stop_requested():
                return
            self._save(record, ever_started=True, execution_boot_id=self.boot_id)
            self._exec(["docker", "start", record["container_name"]], timeout=60)
            self._save(record, state="running", detail="Recovered existing created container")
        elif state.get("Running"):
            self._running_containers[record["id"]] = (
                record.get("gpu_uuid"), container.get("Id"), record["spec"]["resources"]["ram_mb"])
            # Recovery can find a live process while the durable intent still
            # says starting. Enter running before any stop/metrics persistence
            # so this execution segment is closed only after confirmed exit.
            if record["state"] != "running" or previous_boot:
                self._save(record, state="running", execution_boot_id=self.boot_id, detail="Reattached to existing container")
            elif "_timing" in record:
                self._save(record)
            if overdue:
                self._exec(["docker", "stop", "--time", "10", record["container_name"]], timeout=30)
        elif state.get("Status") in ("exited", "dead"):
            # Docker retains logs; snapshot them only once the container is closed.
            with open(self._output(record) / f"attempt-{record['attempt']}.log", "wb") as log:
                subprocess.run(["docker", "logs", record["container_name"]], stdout=log, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, timeout=30, shell=False, env=self._docker_environment())
            if finished_at is None and "_timing" in record:
                record["_timing"]["complete"] = False
            exit_code = state.get("ExitCode", 1)
            # SIGKILL, SIGTERM and Docker's unknown-exit code can follow a host shutdown.
            if previous_boot and not state.get("OOMKilled") and exit_code in (137, 143, 255):
                self._reboot_exit(record, exit_code)
            else:
                self._finish(record, exit_code, finished_at=finished_at)

    def _previous_boot(self, record):
        if record.get("execution_boot_id"):
            return bool(self.boot_id and record["execution_boot_id"] != self.boot_id)
        # Older workers persisted timing and sequence data before boot IDs existed.
        observed = record.get("_timing", {}).get("segment_started_at") or record.get("updated")
        return bool(self.boot_started_at and observed and observed < self.boot_started_at)

    def _reboot_exit(self, record, exit_code=None):
        if record.get("stop_action") or (self._output(record) / "STOP").exists():
            self._finish(record, exit_code, timing_uncertain=True)
            return
        if record["spec"].get("planning", {}).get("lease_seconds"):
            self._save(record, state="interrupted", execution_stopped=True, lease_lost=True,
                       exit_code=exit_code, _timing_uncertain=True, detail="节点重启，等待租约接管")
            return
        eligible = False
        if record["spec"].get("resume_supported") is False:
            detail = "节点重启后训练中断，算法未配置续训入口"
        elif self._checkpoint(record):
            eligible = True
            detail = "节点重启后训练中断，已请求中控从本地检查点续训"
        else:
            detail = "节点重启后训练中断，缺少校验通过的本地检查点"
        self._save(record, state="interrupted", execution_stopped=True, exit_code=exit_code,
                   reboot_interrupted=True, resume_after_reboot=eligible, _timing_uncertain=True, detail=detail)

    def _metrics(self, record):
        try:
            value = common.read_json(self._output(record) / "latest_metrics.json", {})
            if isinstance(value, dict) and value != record.get("metrics"):
                json.dumps(value, allow_nan=False)
                self._save(record, metrics=value)
        except (ValueError, OSError):
            pass
        try:
            if record["spec"]["backend"] == "docker" and record["state"] in ACTIVE:
                if common.now() - self.log_checked.get(record["id"], 0) < 10:
                    return
                self.log_checked[record["id"]] = common.now()
                from .runtime_observation import observe
                observation, tail = observe(self, record, common.now())
                self._save(record, runtime=observation)
                if tail is None:
                    return  # Preserve the last log, with an explicit observation error.
            else:
                path = self._output(record) / f"attempt-{record['attempt']}.log"
                if not path.is_file():
                    return
                with open(path, "rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 16000))
                    tail = stream.read(16000).decode("utf-8", errors="replace")
            if tail != record.get("log_tail", ""):
                self._save(record, log_tail=tail)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            pass

    def _snapshot_files(self, record):
        from .result_delivery import lightweight
        if lightweight(self.db, record) is not None:
            if record["state"] in TERMINAL:
                if record["spec"]["backend"] == "demo" and _pid_alive(record.get("worker_pid")):
                    return
                # The independent result lane scans terminal records too. Keep
                # file parsing and its database errors outside execution/heartbeat.
                if not record.get("archive_scanned"):
                    self._save(record, archive_scanned=True)
            return
        if record.get("archive_scanned") or record["state"] not in TERMINAL:
            return
        if record["spec"]["backend"] == "demo" and _pid_alive(record.get("worker_pid")):
            return  # An interrupted orphan might still be flushing its checkpoint.
        output = self._output(record)
        cache = self.root / "upload_cache" / record["id"]
        cache.mkdir(parents=True, exist_ok=True)
        if output.exists():
            for parent, directories, files in os.walk(output, followlinks=False):
                directories[:] = [item for item in directories if not (Path(parent) / item).is_symlink()]
                for name in files:
                    if name == "STOP" or name.startswith(".write-") or name.endswith(".tmp"):
                        continue
                    source = Path(parent) / name
                    if source.is_symlink() or not source.is_file():
                        continue
                    relative = source.relative_to(output).as_posix()
                    common.safe_child(output, relative)
                    before = source.stat()
                    temporary = cache / "snapshot.tmp"
                    shutil.copyfile(source, temporary)
                    after = source.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        temporary.unlink(missing_ok=True)
                        return
                    sha = common.sha256_file(temporary)
                    destination = cache / sha
                    os.replace(temporary, destination)
                    with self.db:
                        self.db.execute("INSERT OR IGNORE INTO uploads(job_id,name,sha,size,path) VALUES(?,?,?,?,?)",
                                        (record["id"], relative, sha, before.st_size, str(destination)))
        self._save(record, archive_scanned=True)

    def _uploads(self, chunks=4):
        if not self.online:
            return
        retry = self.db.execute("SELECT value FROM node_delivery_meta WHERE key='legacy_next_retry_at'").fetchone()
        if retry and json.loads(retry[0]) > common.now():
            return
        for job, name, sha, size, path, offset in self.db.execute(
                "SELECT u.job_id,u.name,u.sha,u.size,u.path,u.offset FROM uploads u LEFT JOIN legacy_upload_policy p "
                "ON p.job_id=u.job_id AND p.name=u.name AND p.sha=u.sha WHERE u.complete=0 "
                "AND COALESCE(p.disposition,'automatic')!='retained' ORDER BY u.job_id,u.name").fetchall():
            if chunks <= 0:
                break
            base = {"job_id": job, "name": name, "sha256": sha, "size": size}
            self.active_legacy_upload = {**base, "confirmed_bytes": offset, "total_bytes": size}
            try:
                url = self.config["hub_url"].rstrip("/") + "/api/upload"
                response = common.api_request(url, self.config["token"], {**base, "offset": 0, "data": ""})
                offset = response["offset"]
                if not isinstance(offset, int) or not 0 <= offset <= size:
                    raise ValueError("Hub returned invalid upload offset")
                if response.get("complete") and offset != size:
                    raise ValueError("Incomplete legacy file must not be marked complete")
                while not response.get("complete") and chunks > 0:
                    disposition = self.db.execute("SELECT disposition FROM legacy_upload_policy WHERE job_id=? AND name=? AND sha=?", (job, name, sha)).fetchone()
                    if disposition and disposition[0] == "retained":
                        break  # Reviewed migration takes effect at the next acknowledged chunk boundary.
                    with open(path, "rb") as stream:
                        stream.seek(offset)
                        block = stream.read(512 * 1024)
                    response = common.api_request(url, self.config["token"], {
                        **base, "offset": offset, "data": base64.b64encode(block).decode("ascii")})
                    next_offset = response["offset"]
                    if not isinstance(next_offset, int) or not offset <= next_offset <= size:
                        raise ValueError("Hub returned invalid upload offset")
                    if response.get("complete") and next_offset != size:
                        raise ValueError("Incomplete legacy file must not be marked complete")
                    if not response.get("complete") and next_offset <= offset:
                        raise ValueError("Upload made no progress")
                    offset = next_offset
                    chunks -= 1
                    self.active_legacy_upload["confirmed_bytes"] = offset
                    with self.db:
                        self.db.execute("UPDATE uploads SET offset=?,complete=? WHERE job_id=? AND name=? AND sha=?",
                                        (offset, int(bool(response.get("complete"))), job, name, sha))
                        self.db.execute("INSERT INTO node_delivery_meta VALUES ('last_byte_progress_at',?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(common.now()),))
                with self.db:
                    self.db.execute("UPDATE uploads SET offset=?,complete=? WHERE job_id=? AND name=? AND sha=?",
                                    (offset, int(bool(response.get("complete"))), job, name, sha))
                self.result_delivery._meta(self.db, "legacy_next_retry_at", 0)
                if response.get("complete"):
                    self.result_delivery._meta(self.db, "last_file_completed_at", common.now())
            except (OSError, ValueError, RuntimeError, TimeoutError) as error:
                self.last_error = "Archive sync deferred: " + self.result_delivery._error(error)
                retry_count = self.db.execute("SELECT value FROM node_delivery_meta WHERE key='legacy_retry_count'").fetchone()
                retry_count = (json.loads(retry_count[0]) if retry_count else 0) + 1
                for key, value in (("legacy_error", self.last_error), ("legacy_error_at", common.now()),
                                   ("legacy_retry_count", retry_count), ("legacy_next_retry_at", common.now() + min(30, 2**min(retry_count, 5)))):
                    self.result_delivery._meta(self.db, key, value)
                return
            finally:
                self.active_legacy_upload = None

    def tick(self, stop_requested=None, *, include_jobs=True):
        worker_database.raise_storage_fault(self.db)
        """One durable cycle; losing Hub connectivity never abandons local ownership."""
        self.result_delivery.start()
        self.execution_transfer.start()
        self.maintenance.tick()
        def exiting():
            return stop_requested is not None and stop_requested()

        def result():
            jobs = {"jobs": self.records()} if include_jobs else {"job_counts": dict(self.db.execute(
                "SELECT json_extract(record,'$.state'),COUNT(*) FROM tasks GROUP BY json_extract(record,'$.state')"))}
            return {"online": self.online, "mode": self.mode, **jobs, "error": self.last_error,
                    "compute_control": getattr(self, "last_compute_control", None),
                    "controller_agent": self._meta("controller_agent", {}), "availability": getattr(self, "last_availability", {})}

        if exiting():
            return result()
        self._poll_preparation()
        self._running_containers.clear()
        for record in self.records(ACTIVE):
            if exiting():
                return result()
            try:
                if stop_requested is None:
                    self._reconcile(record)
                else:
                    self._reconcile(record, stop_requested=stop_requested)
                self._metrics(record)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.last_error = str(error)[:1000]
        if exiting():
            return result()
        # Only idle heartbeats can reuse a previous tick's probe. Every start
        # below still requires a fresh Docker and GPU check.
        snapshot = self.snapshot(reuse_hardware=not self._running_containers, heartbeat=True)
        self.last_availability = snapshot.get("availability", {})
        self._availability_tick(snapshot)
        if exiting():
            return result()
        previous = snapshot.get("compute_control") or {}
        self._sync(snapshot)
        snapshot = self.snapshot(reuse_hardware=True, heartbeat=True)
        # Do not repeat an entire Docker inventory in the same idle cycle.
        if (previous.get("phase") not in ("released", "stopped") or not snapshot.get("update_quiescent")
                or previous.get("intent") != compute_policy.control_intent(snapshot["availability"])):
            self._availability_tick(snapshot)
        if exiting():
            return result()
        if self.mode == "drain":
            snapshot["policy"]["run_enabled"] = False
        for record in self.records(("assigned", "preparing")):
            if exiting():
                return result()
            if record["state"] in ("assigned", "preparing") and not self.maintenance.cleaning and not snapshot.get("availability", {}).get("stopping"):
                try:
                    self._prepare(record, snapshot)
                except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                    self._save(record, state="failed", detail="Preparation failed: " + str(error)[:1000])
        for record in sorted(self.records(("ready",)), key=lambda item: -item["spec"]["priority"]):
            if exiting():
                return result()
            if record["state"] != "ready" or self.maintenance.cleaning:
                continue
            # Refresh telemetry immediately before each start, not just at heartbeat.
            fresh = self.snapshot()
            active = [{"spec": task["spec"], "gpu_uuid": task.get("gpu_uuid")}
                      for task in self.records(ACTIVE)]
            choice = scheduler.select_device(record["spec"], fresh, active)
            if exiting():
                return result()
            if choice is not None:
                try:
                    if stop_requested is None:
                        self._start(record, choice)
                    else:
                        self._start(record, choice, stop_requested=stop_requested)
                except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                    # If Docker create/start ACK was lost, keep persisted intent and inspect next tick.
                    if record["spec"]["backend"] == "docker" and record["state"] == "starting":
                        self._save(record, detail="Start outcome pending inspection: " + str(error)[:700])
                    else:
                        self._save(record, state="failed", detail="Start failed: " + str(error)[:1000])
        for row in self.db.execute("SELECT record FROM tasks WHERE COALESCE(json_extract(record, '$.archive_scanned'),0)=0").fetchall():
            record = json.loads(row[0])
            try:
                self._metrics(record)
                self._snapshot_files(record)
            except (OSError, ValueError) as error:
                self.last_error = "Archive snapshot deferred: " + str(error)[:500]
        self._uploads()
        if not self.maintenance.cleaning or self.project_delivery.installing:
            self.project_delivery.tick()
        return result()


def run(config_path, once=False):
    agent = Agent(config_path)
    parsed = urllib.parse.urlsplit(agent.config["hub_url"])
    public_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    print(f"Node {agent.config['node_id']} connecting to {public_url}", flush=True)
    previous_status = None
    try:
        while True:
            state = agent.tick(include_jobs=False)
            status = (state["online"], state.get("error"))
            if status != previous_status:
                message = f"Node {agent.config['node_id']}: " + ("Hub online" if state["online"] else "Hub offline; cached ready tasks continue locally")
                if state.get("error"):
                    message += "; " + str(state["error"])
                print(message.replace(agent.config["token"], "[redacted]"), flush=True)
                previous_status = status
            if once:
                return
            time.sleep(max(0.1, float(agent.config.get("poll_seconds", 5))))
    except KeyboardInterrupt:
        # Docker containers intentionally survive node-agent shutdown. They are recovered by inspect.
        for record in agent.records():
            if record["spec"]["backend"] == "demo" and record["state"] in ACTIVE:
                common.atomic_json(agent._output(record) / "STOP", {"reason": "agent stopping"})
    finally:
        agent.close()
