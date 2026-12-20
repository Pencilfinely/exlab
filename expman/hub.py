"""Durable experiment coordinator and authenticated, resumable result archive.

The service is intended for localhost or a trusted private network. Put TLS in
front of it before carrying bearer tokens over an untrusted network.
"""
from __future__ import annotations

import base64
import binascii
from contextlib import closing, contextmanager
import csv
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
from urllib.parse import parse_qs, urlsplit
import uuid
import zipfile

from . import __version__
from .common import atomic_json, expand_grid, now, read_json, safe_child, sha256_file, validate_task
from .scheduler import choose_assignment, recovery_restrictions
from .matrix import MatrixHubMixin, initialize as initialize_matrices
from .record_tags import RecordTagsHubMixin, initialize as initialize_record_tags
from .mobile import MobileHubMixin, initialize as initialize_mobile
from .centers import CenterHubMixin, initialize as initialize_centers, open_remote
from .node_policy import (NodePolicyHubMixin, initialize as initialize_node_policies,
                          validate_snapshot as validate_policy_snapshot, CAPABILITY as NODE_POLICY_CAPABILITY)
from .result_hub import ResultHubMixin, initialize as initialize_results
from . import execution_lease, result_protocol
from . import host_control, node_catalog
from .compute_policy import (ComputePolicyHubMixin, initialize as initialize_compute, apply as apply_compute,
                             validate_snapshot as validate_compute_snapshot)
from .execution_control import ExecutionControlHubMixin, initialize as initialize_execution, validate_state
from .hub_read_model import initialize as initialize_read_model, PENDING_SQL, TERMINAL_SQL
from .hub_lock import HubLock
from .center_storage import CenterMaintenance, archive_signature, eligible_bundles
from .project_cleanup import owned_path


TERMINAL = frozenset(("succeeded", "canceled", "failed", "paused", "interrupted"))
STATES = TERMINAL | {"queued", "assigned", "preparing", "ready", "starting", "running"}
PROGRESS = {state: rank for rank, state in enumerate(("queued", "assigned", "preparing", "ready", "starting", "running"))}
MAX_CHUNK = 512 * 1024
MAX_BODY = 2 * 1024 * 1024
MAX_PROJECT_SIZE = 32 * 1024**3
MAX_INTEGER = 2**63 - 1


class APIError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _integer(value, name, minimum=0, maximum=MAX_INTEGER):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise APIError(400, f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _identifier(value, name="job_id"):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise APIError(400, f"{name} must be a UUID hex string")
    return value


def _object(value, name):
    if not isinstance(value, dict):
        raise APIError(400, f"{name} must be an object")
    return value


def _number(value, name, minimum=0, maximum=10**12):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise APIError(400, f"Invalid numeric {name}")


def _timing(value):
    """Validate a complete worker sample without relying on wall-clock order."""
    value = _object(value, "timing")
    fields = ("started_at", "finished_at", "elapsed_seconds", "observed_at", "complete")
    if any(key not in value for key in fields):
        raise APIError(400, "timing must include started_at, finished_at, elapsed_seconds, observed_at and complete")
    for key in fields[:-1]:
        if key in ("started_at", "finished_at") and value[key] is None:
            continue
        try:
            _number(value[key], "timing." + key, maximum=float("inf"))
        except OverflowError as error:
            raise APIError(400, "Invalid numeric timing." + key) from error
    if not isinstance(value["complete"], bool):
        raise APIError(400, "timing.complete must be boolean")
    return {key: value[key] for key in fields}


def _snapshot(value):
    """Reject shapes which could crash scheduling; unknown descriptive keys pass."""
    value = _object(value, "snapshot")
    if 'catalog_digest' in value and (not node_catalog.valid_digest(value['catalog_digest'])
                                      or any(key in value for key in node_catalog.FIELDS)):
        raise APIError(400, "Invalid project catalog reference")
    if len(_json(value)) > node_catalog.LEGACY_SNAPSHOT_BYTES:
        raise APIError(400, "snapshot is too large")
    policy = _object(value.get("policy", {}), "snapshot.policy")
    for key in ("run_enabled",):
        if key in policy and not isinstance(policy[key], bool):
            raise APIError(400, f"policy.{key} must be boolean")
    for key in ("max_running", "max_prefetch", "ram_budget_mb", "min_disk_free_mb"):
        if key in policy:
            _integer(policy[key], "policy." + key)
    for key in ("cpu_budget", "speed"):
        if key in policy:
            _number(policy[key], "policy." + key)
    windows = policy.get("windows", [])
    if not isinstance(windows, list) or any(not isinstance(x, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", x) for x in windows):
        raise APIError(400, "policy.windows must contain HH:MM-HH:MM windows")
    if "allow_demo" in value and not isinstance(value["allow_demo"], bool):
        raise APIError(400, "allow_demo must be boolean")
    for key in ("tags", "assets", "allowed_repos"):
        items = value.get(key, [])
        if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(x, str) for x in items):
            raise APIError(400, f"snapshot.{key} must be a string list")
    profiles = _object(value.get("profiles", {}), "snapshot.profiles")
    capabilities = value.get("capabilities", [])
    if not isinstance(capabilities, list) or len(capabilities) > 32 or any(not isinstance(item, str) for item in capabilities):
        raise APIError(400, "snapshot.capabilities must be a string list")
    if any(not isinstance(x, str) for x in profiles.values()):
        raise APIError(400, "snapshot.profiles must map names to image strings")
    templates = value.get('task_templates', [])
    if not isinstance(templates, list) or len(templates) > node_catalog.LEGACY_TEMPLATE_COUNT:
        raise APIError(400, 'snapshot.task_templates must contain at most 100 tasks')
    for template in templates:
        if not isinstance(template, dict) or 'token' in template or 'admin_token' in template:
            raise APIError(400, 'Invalid task template')
        validate_task(template)
    for key in ("free_ram_mb", "disk_free_mb", "ram_admission_mb"):
        if value.get(key) is not None:
            _number(value[key], key)
    gpus = value.get("gpus", [])
    if not isinstance(gpus, list) or len(gpus) > 256:
        raise APIError(400, "snapshot.gpus must be an array")
    uuids = set()
    for gpu in gpus:
        _object(gpu, "GPU")
        identity = gpu.get("uuid")
        if not isinstance(identity, str) or not identity or len(identity) > 200 or identity in uuids:
            raise APIError(400, "GPU UUIDs must be nonempty and unique")
        uuids.add(identity)
        for key in ("free_mb", "total_mb", "reserve_mb", "active_ram_mb"):
            if gpu.get(key) is not None:
                _number(gpu[key], "GPU." + key)
        if "reserve_mb" in gpu and gpu["reserve_mb"] is None:
            raise APIError(400, "GPU.reserve_mb cannot be null")
        if "max_jobs" in gpu:
            _integer(gpu["max_jobs"], "GPU.max_jobs")
        names = gpu.get("profiles", [])
        if not isinstance(names, list) or any(not isinstance(x, str) for x in names):
            raise APIError(400, "GPU.profiles must be a string list")
    validate_policy_snapshot(value)
    validate_compute_snapshot(value)
    return value


def inspect_update_state(db):
    """Report durable remote work; it survives a local controller replacement.

    Only live local requests, imports and file writes gate the cooperative stop.
    Their admission and fencing are checked by Hub.update_status under its lock.
    """
    terminal = tuple(TERMINAL)
    placeholders = ",".join("?" for _ in terminal)
    active = db.execute(f"SELECT COUNT(*) FROM jobs WHERE state NOT IN ({placeholders}) "
                        "OR command_id>command_ack", terminal).fetchone()[0]
    uploads = db.execute("SELECT COUNT(*) FROM uploads u WHERE NOT EXISTS "
                         "(SELECT 1 FROM artifacts a WHERE a.job_id=u.job_id AND a.sha256=u.sha256)").fetchone()[0]
    projects = db.execute("SELECT COUNT(*) FROM project_uploads WHERE completed_digest IS NULL").fetchone()[0]
    deployments = db.execute("SELECT COUNT(*) FROM project_deployments WHERE status NOT IN ('installed','failed','deleted','delete_failed')").fetchone()[0]
    uncertain = 0
    for row in db.execute("SELECT id,last_seen,snapshot FROM nodes"):
        node_id, last_seen, serialized = row
        # Unused enrollments do not need telemetry. Missing or stale proof from
        # other nodes is diagnostic: controller-owned work is checked above and
        # remote nodes can resume synchronization after the controller restarts.
        has_work = db.execute("SELECT 1 FROM jobs WHERE node_id=? LIMIT 1", (node_id,)).fetchone()
        if last_seen == 0 and not has_work:
            continue
        snapshot = json.loads(serialized)
        if now() - last_seen > 45 or snapshot.get("update_quiescent") is not True:
            uncertain += 1
    counts = dict(active_jobs=active, pending_uploads=uploads, pending_projects=projects + deployments,
                  unverified_nodes=uncertain)
    return dict(ready_for_update=True,
                detail="管理端当前可以安装更新；远端实验继续运行，已保存的操作和文件传输在重启后继续同步", **counts)


class Hub(ExecutionControlHubMixin, ComputePolicyHubMixin, ResultHubMixin, MatrixHubMixin, RecordTagsHubMixin, NodePolicyHubMixin, MobileHubMixin, CenterHubMixin):
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = HubLock()
        self.lease_epoch = uuid.uuid4().hex
        self.updating = False
        self.active_update_requests = 0
        self.project_upload_locks = {}
        self.local_imports = None
        self.config = read_json(self.root / "hub.json")
        if self.config is None:
            if (self.root / "hub.sqlite3").exists():
                raise ValueError("Center hub.json is missing while its database exists; restore the original configuration instead of creating a new identity / 请恢复原配置，不要重建连接身份")
            self.config = {"admin_token": secrets.token_urlsafe(32), "nodes": {}}
            atomic_json(self.root / "hub.json", self.config)
            try:
                (self.root / "hub.json").chmod(0o600)
            except OSError:
                pass
        if not isinstance(self.config, dict) or not isinstance(self.config.get("admin_token"), str) or not isinstance(self.config.get("nodes"), dict):
            raise ValueError("Invalid hub.json; do not replace it while jobs exist")
        self.db = sqlite3.connect(self.root / "hub.sqlite3", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS nodes (
                id TEXT PRIMARY KEY, last_seen REAL NOT NULL DEFAULT 0,
                snapshot TEXT NOT NULL DEFAULT '{}', mode TEXT NOT NULL DEFAULT 'run');
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, spec TEXT NOT NULL, node_id TEXT REFERENCES nodes(id),
                state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
                updated REAL NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                seq INTEGER NOT NULL DEFAULT 0, metrics TEXT NOT NULL DEFAULT '{}',
                command_id INTEGER NOT NULL DEFAULT 0, command_ack INTEGER NOT NULL DEFAULT 0,
                action TEXT, resume_after_attempt INTEGER, log_tail TEXT NOT NULL DEFAULT '', timing TEXT);
            CREATE TABLE IF NOT EXISTS submissions (
                request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, ids TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                time REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_job ON events(job_id, event_id);
            CREATE TABLE IF NOT EXISTS artifacts (
                job_id TEXT NOT NULL REFERENCES jobs(id), name TEXT NOT NULL, sha256 TEXT NOT NULL,
                size INTEGER NOT NULL, uploaded REAL NOT NULL,
                PRIMARY KEY(job_id, name, sha256));
            CREATE TABLE IF NOT EXISTS uploads (
                job_id TEXT NOT NULL REFERENCES jobs(id), sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                PRIMARY KEY(job_id, sha256));
            CREATE TABLE IF NOT EXISTS project_uploads (
                id TEXT PRIMARY KEY, size INTEGER NOT NULL, digest TEXT, completed_digest TEXT);
            CREATE TABLE IF NOT EXISTS projects (
                digest TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
                size INTEGER NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS project_deployments (
                digest TEXT NOT NULL REFERENCES projects(digest), node_id TEXT NOT NULL REFERENCES nodes(id),
                revision INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                updated REAL NOT NULL, PRIMARY KEY(digest,node_id));
        """)
        with self.transaction():
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
            if "log_tail" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN log_tail TEXT NOT NULL DEFAULT ''")
            if "timing" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN timing TEXT")
            if "runtime" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN runtime TEXT")
            project_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(projects)")}
            if "bundle_id" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN bundle_id TEXT NOT NULL DEFAULT ''")
            if "deleted_at" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN deleted_at REAL")
            if "cleanup_error" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN cleanup_error TEXT NOT NULL DEFAULT ''")
            if "auto_archived" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN auto_archived INTEGER NOT NULL DEFAULT 0")
            if "last_deployed" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN last_deployed REAL NOT NULL DEFAULT 0")
        for node_id in self.config["nodes"]:
            self.db.execute("INSERT OR IGNORE INTO nodes(id) VALUES (?)", (node_id,))
        self._cleanup_project_archives()
        initialize_matrices(self.db)
        initialize_record_tags(self.db)
        initialize_node_policies(self.db)
        initialize_mobile(self.db)
        initialize_results(self.db)
        initialize_compute(self.db)
        initialize_execution(self.db)
        initialize_read_model(self.db)
        host_control.initialize(self.db)
        node_catalog.initialize(self.db)
        from .agent_tools import initialize as initialize_agent_tools
        from .autonomy import initialize as initialize_autonomy, AgentManager
        initialize_agent_tools(self.db)
        initialize_autonomy(self.db)
        with self.lock:
            if 'display_name' not in {row['name'] for row in self.db.execute('PRAGMA table_info(nodes)')}:
                self.db.execute("ALTER TABLE nodes ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        initialize_centers(self)
        self.autonomy = AgentManager(self)
        self.center_start_sync()
        self.storage_maintenance = CenterMaintenance(self)

    @contextmanager
    def transaction(self):
        with self.lock:
            if hasattr(self, 'center_state'):
                self.center_assert_writable()
            if self.updating:
                raise APIError(503, "Controller is stopping for an update; retry after it restarts")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def ai_settings(self, payload=None):
        from .ai_assist import AIAssist
        return AIAssist(self).settings(payload)

    def ai_test(self, payload):
        from .ai_assist import AIAssist
        return AIAssist(self).test(payload)

    def import_assist(self, payload):
        from .ai_assist import AIAssist
        return AIAssist(self).assist(payload)

    def scheduling_assist(self, payload):
        from .planning import assist
        return assist(self, payload)

    @contextmanager
    def update_request(self):
        """Fence new HTTP mutations while an atomic update stop is accepted."""
        with self.lock:
            if self.updating:
                raise APIError(503, "Controller is stopping for an update; retry after it restarts")
            self.active_update_requests += 1
        try:
            yield
        finally:
            with self.lock:
                self.active_update_requests -= 1

    def update_status(self, stop=False):
        with self.lock:
            result = inspect_update_state(self.db)
            busy_imports = self.local_imports is not None and bool(self.local_imports.threads)
            result.update(inflight_requests=self.active_update_requests,
                          active_imports=len(self.local_imports.threads) if busy_imports else 0,
                          inflight_uploads=len(self.project_upload_locks))
            if self.active_update_requests or busy_imports or self.project_upload_locks:
                result.update(ready_for_update=False, detail="正在处理请求或导入项目，请完成后重试")
            if stop and result["ready_for_update"]:
                # No mutation can enter after this check. Existing background
                # imports and uploads were checked above, under the same lock.
                self.updating = True
            return result

    def close(self):
        self.storage_maintenance.close()
        self.autonomy.close()
        self.center_stop.set()
        if self.center_thread is not None:
            self.center_thread.join(timeout=35)
        if self.local_imports is not None:
            self.local_imports.close()
        with self.center_sync_lock:
            with self.lock:
                self.db.close()

    def project_imports(self):
        with self.lock:
            if self.local_imports is None:
                from .project_import import ProjectImports
                self.local_imports = ProjectImports(self)
            return self.local_imports

    def add_node(self, node_id):
        if not isinstance(node_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", node_id):
            raise ValueError("Node ID must contain 1-64 letters, digits, _, . or -")
        with self.lock:
            # The enrollment CLI can run while this server is online.
            self.config = read_json(self.root / "hub.json", self.config)
            if node_id not in self.config["nodes"]:
                self.config["nodes"][node_id] = secrets.token_urlsafe(32)
                atomic_json(self.root / "hub.json", self.config)
            self.db.execute("INSERT OR IGNORE INTO nodes(id) VALUES (?)", (node_id,))
            return self.config["nodes"][node_id]

    def authenticate(self, header):
        if not isinstance(header, str) or not header.startswith("Bearer "):
            raise APIError(401, "Bearer authentication is required")
        token = header[7:]
        if not token or len(token) > 512:
            raise APIError(401, "Invalid bearer token")
        # Atomic configuration files give this request one credential snapshot.
        # Authentication/health must not queue behind scheduling or a large read.
        config = read_json(self.root / "hub.json", self.config)
        if secrets.compare_digest(token, config["admin_token"]):
            return "admin", None
        for node_id, configured in config["nodes"].items():
            if secrets.compare_digest(token, configured):
                return "node", node_id
        for identity, device in config.get("centers", {}).items():
            if not device.get("revoked") and secrets.compare_digest(token, device["token"]):
                return 'center', identity
        raise APIError(401, "Invalid bearer token")

    def enroll(self, payload):
        from .pairing import validate_pairing
        # Validate all fields before changing the durable enrollment registry.
        pairing = validate_pairing(dict(payload, schema=1, token='validation-placeholder-only'))
        pairing['token'] = self.add_node(pairing['node_id'])
        addresses = self.center_addresses()
        if addresses:
            pairing['hub_urls'] = list(dict.fromkeys([pairing['hub_url'], *addresses]))
        return pairing

    def center_addresses(self):
        return list(dict.fromkeys(value['hub_url'] for value in self.config.get('centers', {}).values()
                                 if value.get('hub_url') and not value.get('revoked')))

    def rename_node(self, payload):
        name = payload.get('name')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise APIError(400, '名称应为 1–80 字')
        with self.transaction():
            if not self.db.execute('SELECT 1 FROM nodes WHERE id=?', (payload.get('node_id'),)).fetchone():
                raise APIError(404, '未知算力端')
            self.db.execute('UPDATE nodes SET display_name=? WHERE id=?', (name.strip(), payload['node_id']))
        return {'saved': True}

    def _event(self, job_id, kind, data):
        self.db.execute("INSERT INTO events(job_id,time,kind,data) VALUES (?,?,?,?)", (job_id, now(), kind, _json(data)))

    @staticmethod
    def _job(row, *, summary=False):
        result = dict(row)
        result["spec"] = json.loads(result["spec"])
        if summary:
            # Imported tasks can embed an entire runner in their command. Polling
            # lists never execute it; workers and /api/job retain the full spec.
            result["spec"].pop("command", None)
        result["metrics"] = json.loads(result["metrics"])
        result["timing"] = json.loads(result["timing"]) if result["timing"] is not None else None
        result["runtime"] = json.loads(result["runtime"]) if result.get("runtime") else None
        for key in ("execution_state", "resume_checkpoint"):
            result[key] = json.loads(result[key]) if result.get(key) else None
        result.pop("resume_after_attempt", None)
        return result

    def _find_job(self, job_id):
        _identifier(job_id)
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise APIError(404, "Unknown job")
        return row

    def _owned(self, job_id, node_id):
        row = self._find_job(job_id)
        if row["node_id"] != node_id:
            raise APIError(403, "Job does not belong to this node")
        return row

    def health(self):
        """Local lifecycle probe, independent of experiment payloads and imports."""
        with closing(sqlite3.connect((self.root / "hub.sqlite3").as_uri() + "?mode=ro",
                                     uri=True, timeout=1)) as reader:
            result = {"health_protocol": 1, "version": __version__, "workspace_id": self.config['workspace_id'],
                      "nodes": reader.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                      "jobs": reader.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]}
            owner = getattr(self, 'desktop_owner', None)
            if owner is not None:
                result['controller_owner'] = {key: owner[key] for key in ('pid', 'nonce', 'version')}
            return result

    @contextmanager
    def _state_reader(self):
        if self.lock.owned():
            # An in-transaction caller must see its own uncommitted changes.
            yield self.db
        else:
            with closing(sqlite3.connect((self.root / "hub.sqlite3").as_uri() + "?mode=ro",
                                         uri=True, timeout=2)) as reader:
                reader.row_factory = sqlite3.Row
                reader.execute("BEGIN")
                yield reader

    def state(self, *, summary=False):
        with self._state_reader() as reader:
            table = "job_summaries" if summary else "jobs"
            rows = reader.execute(f"SELECT * FROM {table} ORDER BY created DESC,id").fetchall()
            labels = [{"id": row["id"]} for row in rows]
            self._attach_record_tags(labels, "job", db=reader)
            handoffs = {row["job_id"]: row for row in reader.execute("SELECT * FROM execution_handoffs")}
            controls = {row["job_id"]: row for row in reader.execute("SELECT * FROM execution_queue_controls")}
            fallbacks = dict(reader.execute("SELECT job_id,seconds FROM execution_fallbacks"))
            deliveries = {(row["job_id"], row["attempt"]): row for row in reader.execute(
                "SELECT job_id,attempt,COUNT(*) AS received,SUM(independent='passed') AS accepted "
                "FROM experiment_results GROUP BY job_id,attempt")}
        with self.lock:
            timestamp = now()
            nodes = self._state_nodes(timestamp)
            projects, project_deletions = [], []
            for row in self.db.execute("SELECT * FROM projects ORDER BY created DESC"):
                project = dict(row)
                project["deployments"] = [dict(item) for item in self.db.execute(
                    "SELECT node_id,revision,status,detail,updated FROM project_deployments WHERE digest=? ORDER BY node_id", (row["digest"],))]
                (project_deletions if project["deleted_at"] is not None else projects).append(project)
            deleted_bundles = {item["bundle_id"] for item in project_deletions if item["bundle_id"]} - {item["bundle_id"] for item in projects}
            for node in nodes:
                node["snapshot"]["task_templates"] = [item for item in node["snapshot"].get("task_templates", [])
                    if item.get("project_bundle_id") not in deleted_bundles]
            result = {"nodes": nodes, "projects": projects, "project_deletions": project_deletions,
                      "tags": self.record_tags()["tags"],
                      "time": timestamp, "version": __version__, 'center': self.center_info()}
            result["agent"] = self.autonomy.summary()
            owner = getattr(self, 'desktop_owner', None)
            if owner is not None:
                result['controller_owner'] = {key: owner[key] for key in ('pid', 'nonce', 'version')}
        # Read a consistent job snapshot without the scheduler lock, then decode
        # and format historical records outside it. All enrichment below uses
        # prefetched rows and must not touch the shared database connection.
        jobs = []
        for row, tags in zip(rows, labels):
            job = self._job(row, summary=summary)
            job.update(tags)
            self._execution_public(job, prefetched=(handoffs, controls))
            if job["id"] in fallbacks:
                job["fallback_seconds"] = fallbacks[job["id"]]
            job.pop("log_tail", None)
            if job.get("runtime"):
                job["runtime"].pop("diagnostics", None)
            received = deliveries.get((job["id"], max(1, job["attempt"])))
            job["delivery"] = {"results_received": received["received"] if received else 0,
                               "independently_accepted": (received["accepted"] or 0) if received else 0}
            jobs.append(job)
        result["jobs"] = jobs
        return result

    def inspection_state(self):
        """Rule facts do not need programs, metrics, labels, projects or deliveries."""
        with self.lock:
            jobs = []
            handoffs = {row["job_id"]: row for row in self.db.execute("SELECT * FROM execution_handoffs")}
            controls = {row["job_id"]: row for row in self.db.execute("SELECT * FROM execution_queue_controls")}
            for row in self.db.execute(
                    "SELECT id,state,node_id,attempt,generation,command_id,command_ack,execution_state,"
                    "json_extract(spec,'$.backend') AS backend,json_extract(spec,'$.resume_supported') AS resumable,"
                    "json_extract(spec,'$.priority') AS priority FROM job_summaries ORDER BY created DESC,id"):
                job = {key: row[key] for key in ("id", "state", "node_id", "attempt", "generation", "command_id", "command_ack", "execution_state")}
                job["spec"] = {"backend": row["backend"], "resume_supported": bool(row["resumable"]), "priority": row["priority"] or 0}
                self._execution_public(job, prefetched=(handoffs, controls))
                jobs.append(job)
            return {"jobs": jobs, "nodes": self._state_nodes(now())}

    def _state_nodes(self, timestamp):
        nodes = []
        for row in self.db.execute("SELECT * FROM nodes ORDER BY id"):
            item = dict(row)
            item["snapshot"] = node_catalog.hydrate(self.db, item["id"], json.loads(item["snapshot"]))
            delivery = self.db.execute("SELECT value,updated FROM node_delivery_status WHERE node_id=?", (item["id"],)).fetchone()
            if delivery:
                item["snapshot"]["delivery"] = {**json.loads(delivery["value"]), "observed_at": delivery["updated"]}
            item["online"] = timestamp - item["last_seen"] <= 45
            item["resource_policy"] = self._node_resource_policy(item["id"])
            item["compute_policy"] = self._compute_policy(item["id"])
            item["snapshot"]["node_mode"] = item["mode"]
            if item["compute_policy"] or "compute-control-v2" in item["snapshot"].get("capabilities", []):
                apply_compute(item["snapshot"], item["compute_policy"] or {})
            host_control.overlay(self, item, timestamp)
            nodes.append(item)
        return nodes

    def submit(self, payload):
        _object(payload, "request")
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise APIError(400, "request_id must be a nonempty string of at most 200 characters")
        spec = validate_task(payload.get("spec"))
        specs = expand_grid(spec, payload["grid"]) if "grid" in payload else [spec]
        with self.transaction():
            tag_ids = self._validate_tag_ids(payload.get("tag_ids", []), check_exists=False)
            fingerprint_data = {"specs": specs, "tag_ids": tag_ids} if tag_ids else specs
            fingerprint = hashlib.sha256(_json(fingerprint_data).encode()).hexdigest()
            self._validate_scheduling_nodes(specs)
            previous = self.db.execute("SELECT * FROM submissions WHERE request_id=?", (request_id,)).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise APIError(409, "request_id already identifies a different submission")
                return {"ids": json.loads(previous["ids"])}
            self._validate_tag_ids(tag_ids)
            ids, timestamp = [], now()
            for item in specs:
                job_id = uuid.uuid4().hex
                ids.append(job_id)
                self.db.execute("INSERT INTO jobs(id,spec,state,created,updated) VALUES (?,?,?,?,?)", (job_id, _json(item), "queued", timestamp, timestamp))
                self._inherit_fallback(job_id, item)
                self._set_record_tags("job", job_id, tag_ids)
                self._event(job_id, "submitted", {"request_id": request_id})
            self.db.execute("INSERT INTO submissions VALUES (?,?,?)", (request_id, fingerprint, _json(ids)))
            self._assign()
            return {"ids": ids}

    def set_mode(self, payload):
        _object(payload, "request")
        mode, node_id = payload.get("mode"), payload.get("node_id")
        if mode not in ("run", "drain") or not isinstance(node_id, str):
            raise APIError(400, "node_id and mode run/drain are required")
        with self.transaction():
            if "expected_mode" in payload:
                node = self.db.execute("SELECT mode FROM nodes WHERE id=?", (node_id,)).fetchone()
                if node is None:
                    raise APIError(404, "Unknown node")
                if node["mode"] != payload["expected_mode"]:
                    raise APIError(409, "节点策略已变化，请刷新后确认")
            if self.db.execute("UPDATE nodes SET mode=? WHERE id=?", (mode, node_id)).rowcount != 1:
                raise APIError(404, "Unknown node")
            # A human reasserting the same drain mode is still a new personal-use intent.
            self.db.execute("DELETE FROM agent_managed_policies WHERE kind='node_mode' AND target=?", (node_id,))
            self._assign()
        return {"node_id": node_id, "mode": mode}

    def action(self, payload):
        _object(payload, "request")
        action = payload.get("action")
        if action not in ("stop", "resume", "cancel"):
            raise APIError(400, "action must be stop, resume or cancel")
        with self.transaction():
            row = self._find_job(payload.get("job_id"))
            if "expected_command_id" in payload and row["command_id"] != payload["expected_command_id"]:
                raise APIError(409, "此实验已收到其他操作，请刷新后确认结果")
            self.db.execute("DELETE FROM agent_managed_stops WHERE job_id=?", (row["id"],))
            if action == "resume" and self._project_is_deleted(json.loads(row["spec"])):
                raise APIError(409, "This project was deleted; import and deploy it again before submitting a new experiment")
            if action == "resume" and json.loads(row["spec"]).get("resume_supported") is False:
                if (row["state"] in ("interrupted", "paused", "failed")
                        and self._profile_grant(row["id"], json.loads(row["spec"]))
                        and self._queue_handoff(row, row["node_id"], "从平台断点恢复")):
                    self._assign()
                    return {"id": row["id"], "command_id": row["command_id"], "action": "resume"}
                raise APIError(409, "This algorithm does not provide configured native resume; submit a new experiment")
            canceled = self.db.execute("UPDATE execution_handoffs SET status='canceled',updated=? WHERE job_id=? AND status IN ('requested','waiting_checkpoint','waiting_capacity')", (now(), row["id"]))
            if canceled.rowcount:
                self._event(row["id"], "handoff_canceled", {"action": action})
            if row["action"] == action and row["command_id"] > row["command_ack"]:
                return {"id": row["id"], "command_id": row["command_id"], "action": action}
            if action == "resume" and row["state"] not in ("interrupted", "paused", "failed"):
                raise APIError(409, "Only interrupted, paused or failed jobs can resume")
            if action == "stop" and row["state"] in TERMINAL and row["resume_after_attempt"] is None and not canceled.rowcount:
                raise APIError(409, "This job has already stopped")
            if action == "cancel" and row["state"] == "canceled":
                return {"id": row["id"], "command_id": row["command_id"], "action": action}
            if action == "cancel" and row["state"] == "succeeded":
                raise APIError(409, "A successful job cannot be canceled")
            return self._issue_command(row, action)

    def _issue_command(self, row, action, *, reason=None):
        command_id = row["command_id"] + 1
        # A queued, unowned job has no worker to acknowledge the command.
        if row["node_id"] is None:
            if action == "resume":
                raise APIError(409, "An unassigned job cannot resume")
            self.db.execute("UPDATE jobs SET state='canceled',updated=?,action=?,command_id=?,command_ack=? WHERE id=?",
                            (now(), action, command_id, command_id, row["id"]))
        else:
            resume_after = row["attempt"] if action == "resume" else row["resume_after_attempt"]
            self.db.execute("UPDATE jobs SET updated=?,action=?,command_id=?,resume_after_attempt=? WHERE id=?",
                            (now(), action, command_id, resume_after, row["id"]))
        command = {"action": action, "command_id": command_id}
        self._event(row["id"], "command", {**command, "reason": reason} if reason else command)
        return {"id": row["id"], **command}

    def poll_execution_leases(self):
        with self.lock:
            if (self.updating or self.center_state["mode"] != "primary"
                    or not self.db.execute("SELECT 1 FROM execution_leases WHERE expired=0 AND (deadline<=? OR epoch!=?) LIMIT 1",
                                           (time.monotonic(), self.lease_epoch)).fetchone()):
                return
            with self.transaction():
                self._assign()

    def _assign(self):
        self._expire_leases()
        offline = self._offline_fallbacks()
        if (not offline and not self.db.execute("SELECT 1 FROM job_summaries j LEFT JOIN execution_queue_controls c ON c.job_id=j.id "
                                "WHERE j.state='queued' AND j.node_id IS NULL AND COALESCE(c.hold,0)=0 LIMIT 1").fetchone()
                and not self.db.execute("SELECT 1 FROM execution_handoffs WHERE status IN "
                                        "('requested','waiting_checkpoint','waiting_capacity') LIMIT 1").fetchone()):
            return
        cached_nodes = None
        def scheduling_nodes():
            nonlocal cached_nodes
            if cached_nodes is None:
                cached_nodes = self._scheduling_nodes()
            return cached_nodes
        counts = {}
        for row in self.db.execute(f"SELECT node_id FROM job_summaries WHERE node_id IS NOT NULL AND state NOT IN ({TERMINAL_SQL})"):
            counts[row["node_id"]] = counts.get(row["node_id"], 0) + 1
        pending = [dict(row) for row in self.db.execute("SELECT j.id,j.created,c.priority AS queue_priority FROM job_summaries j LEFT JOIN execution_queue_controls c ON c.job_id=j.id "
                                                       "WHERE j.state='queued' AND j.node_id IS NULL AND COALESCE(c.hold,0)=0")]
        for row in pending:
            row["spec"] = self.db.execute("SELECT spec FROM jobs WHERE id=?", (row["id"],)).fetchone()[0]
        pending.sort(key=lambda row: (-(row["queue_priority"] if row["queue_priority"] is not None else json.loads(row["spec"])["priority"]) - min(20, (now() - row["created"]) / 3600),
                                     json.loads(row["spec"]).get("planning", {}).get("deadline") or float("inf"), row["created"], row["id"]))
        self._maintain_handoffs(scheduling_nodes, counts, offline)
        for row in pending:
            spec = json.loads(row["spec"])
            nodes = scheduling_nodes()
            assignment = choose_assignment(spec, nodes, counts)
            if assignment is None:
                continue
            node_id = assignment["node_id"]
            self._protect_assignment(self._fallback(row["id"]), assignment, nodes)
            self.db.execute("UPDATE jobs SET node_id=?,spec=?,state='assigned',updated=? WHERE id=?", (node_id, _json(assignment["spec"]), now(), row["id"]))
            self._record_execution_owner(row["id"], node_id)
            counts[node_id] = counts.get(node_id, 0) + 1
            from .scheduler import duration_estimate
            for node in nodes:
                if node["id"] == node_id:
                    node["queued_work_seconds"] += duration_estimate(assignment["spec"], node)
            self._event(row["id"], "assigned", {"node_id": node_id})

    def sync(self, node_id, payload):
        _object(payload, "request")
        if payload.get("node_id") != node_id:
            raise APIError(403, "node_id does not match bearer token")
        snapshot = _snapshot(payload.get("snapshot"))
        reports = payload.get("reports", [])
        if not isinstance(reports, list) or len(reports) > 1000:
            raise APIError(400, "reports must be an array with at most 1000 entries")
        project_reports = payload.get("project_reports", [])
        if not isinstance(project_reports, list) or len(project_reports) > 100:
            raise APIError(400, "project_reports must be an array with at most 100 entries")
        with self.transaction():
            catalog = snapshot.get('catalog_digest')
            if catalog and not self.db.execute('SELECT 1 FROM node_catalogs WHERE node_id=? AND digest=?',
                                               (node_id, catalog)).fetchone():
                return {'catalog_needed': catalog}
            self._expire_leases()
            lease_requests = _object(payload.get("lease_requests", {}), "lease requests")
            project_checked = []
            for report in project_reports:
                _object(report, "project report")
                digest = self._project_digest(report.get("digest"))
                revision = _integer(report.get("revision"), "revision", 1)
                status, detail = report.get("status"), report.get("detail", "")
                if status not in ("downloading", "installing", "installed", "failed", "deleting", "deleted", "delete_failed") or not isinstance(detail, str) or len(detail) > 1000:
                    raise APIError(400, "Invalid project installation report")
                owned = self.db.execute("SELECT d.revision,d.status,p.deleted_at FROM project_deployments d JOIN projects p ON p.digest=d.digest WHERE d.digest=? AND d.node_id=?", (digest, node_id)).fetchone()
                if not owned:
                    raise APIError(403, "Project was not deployed to this node")
                deleting = owned["deleted_at"] is not None
                if (revision == owned["revision"] and deleting == (status in ("deleting", "deleted", "delete_failed"))
                        and (owned["status"] not in ("deleted", "delete_failed") or status == owned["status"])):
                    project_checked.append((digest, revision, status, detail, owned['status']))
            # Validate the entire batch before accepting any report or heartbeat.
            checked = []
            for report in reports:
                _object(report, "report")
                row = self._find_job(report.get("id"))
                if not self._execution_fence(row, node_id, report.get("generation", 1)):
                    continue
                seq = _integer(report.get("seq"), "seq", 1)
                attempt = _integer(report.get("attempt", 0), "attempt")
                state = {"completed": "succeeded", "cancelled": "canceled"}.get(report.get("state"), report.get("state"))
                if not isinstance(state, str) or state not in STATES or state == "queued":
                    raise APIError(400, "Invalid reported state")
                detail = report.get("detail", "")
                if not isinstance(detail, str) or len(detail) > 8192:
                    raise APIError(400, "detail must be a string of at most 8192 characters")
                metrics = _object(report.get("metrics", {}), "metrics")
                if len(_json(metrics)) > 128 * 1024:
                    raise APIError(400, "metrics are too large")
                log_tail = report.get("log_tail")
                if "log_tail" in report and (not isinstance(log_tail, str) or len(log_tail.encode("utf-8")) > 16 * 1024):
                    raise APIError(400, "log_tail must be a string of at most 16 KiB UTF-8")
                command_ack = _integer(report.get("command_ack", 0), "command_ack", 0, row["command_id"])
                timing = _timing(report["timing"]) if "timing" in report else None
                runtime = None
                if "runtime" in report:
                    from .runtime_observation import validate as validate_runtime
                    try:
                        runtime = validate_runtime(report["runtime"], attempt)
                    except (ValueError, TypeError, OverflowError) as error:
                        raise APIError(400, "Invalid runtime observation") from error
                execution = validate_state(report["execution_state"], attempt, row["generation"]) if "execution_state" in report else None
                if execution and execution["stopped_confirmed"] and state not in TERMINAL:
                    raise APIError(400, "A live execution cannot confirm it stopped")
                checked.append((report, seq, attempt, state, detail, metrics, command_ack, log_tail, timing, runtime, execution))
            previous_catalog = self.db.execute("SELECT json_extract(snapshot,'$.catalog_digest') FROM nodes WHERE id=?",
                                               (node_id,)).fetchone()[0]
            self.db.execute("UPDATE nodes SET last_seen=?,snapshot=? WHERE id=?", (now(), _json(snapshot), node_id))
            if previous_catalog and previous_catalog != catalog:
                self.db.execute("DELETE FROM node_catalogs WHERE node_id=? AND digest=?", (node_id, previous_catalog))
            for digest, revision, status, detail, previous_status in project_checked:
                timestamp = now()
                if status == 'installed' and previous_status != 'installed':
                    self.db.execute('UPDATE projects SET last_deployed=? WHERE digest=?', (timestamp, digest))
                self.db.execute("UPDATE project_deployments SET status=?,detail=?,updated=? "
                                "WHERE digest=? AND node_id=? AND revision=? AND (status!=? OR detail!=?)",
                                (status, detail, timestamp, digest, node_id, revision, status, detail))
            if catalog and not previous_catalog:
                # Old workers leave these deliveries terminal. A worker using the
                # new protocol can complete them from the verified local archive.
                self.db.execute("UPDATE project_deployments SET revision=revision+1,status='queued',detail='',updated=? "
                                "WHERE node_id=? AND status='failed' AND detail=? AND digest IN "
                                "(SELECT digest FROM projects WHERE deleted_at IS NULL)",
                                (now(), node_id, 'Too many saved templates; remove unused presets before installing'))
            ack = {}
            finished_running = False
            for report, seq, attempt, state, detail, metrics, command_ack, log_tail, timing, runtime, execution in checked:
                row = self._owned(report["id"], node_id)
                # Commands are acknowledged independently of report sequence.
                if command_ack > row["command_ack"]:
                    self.db.execute("UPDATE jobs SET command_ack=? WHERE id=?", (command_ack, row["id"]))
                if seq <= row["seq"]:
                    ack[row["id"]] = row["seq"]
                    continue
                resume = row["resume_after_attempt"] is not None and attempt > row["resume_after_attempt"]
                cancel = row["action"] == "cancel" and state == "canceled" and attempt == row["attempt"]
                valid = attempt >= row["attempt"]
                if attempt > max(1, row["attempt"]) and not resume:
                    valid = False
                if row["state"] in TERMINAL and (state != row["state"] or attempt != row["attempt"]) and not (resume or cancel):
                    valid = False
                if attempt == row["attempt"] and state in PROGRESS and row["state"] in PROGRESS and PROGRESS[state] < PROGRESS[row["state"]]:
                    valid = False
                leased = json.loads(row["spec"]).get("planning", {}).get("lease_seconds")
                if leased and not (resume or cancel) and self.db.execute(
                        "SELECT 1 FROM execution_leases WHERE job_id=? AND generation=? AND attempt=? AND expired=1",
                        (row["id"], row["generation"], attempt)).fetchone():
                    valid = False
                if valid:
                    if row["state"] in ("starting", "running") and state in TERMINAL and attempt == row["attempt"]:
                        finished_running = True
                    timestamp = now()
                    # The worker owns accumulated runtime, including offline runs.
                    # An old worker's report makes timing unknown instead of leaving
                    # a stale running sample to continue ticking after a transition.
                    serialized_timing = _json({**timing, "received_at": timestamp}) if timing is not None else None
                    self.db.execute("UPDATE jobs SET state=?,detail=?,attempt=?,seq=?,metrics=?,updated=?,resume_after_attempt=?,log_tail=?,timing=? WHERE id=?", (state, detail, attempt, seq, _json(metrics), timestamp, None if resume or cancel else row["resume_after_attempt"], row["log_tail"] if log_tail is None else log_tail, serialized_timing, row["id"]))
                    self.db.execute("UPDATE jobs SET runtime=? WHERE id=?",
                                    (_json({**runtime, "received_at": timestamp}) if runtime is not None else None, row["id"]))
                    self.db.execute("UPDATE jobs SET execution_state=? WHERE id=?", (_json(execution) if execution else None, row["id"]))
                    if leased and state in TERMINAL:
                        if state == "interrupted" and report.get("lease_lost") is True and execution and execution["stopped_confirmed"]:
                            self.db.execute("UPDATE execution_leases SET deadline=0 WHERE job_id=? AND expired=0", (row["id"],))
                        else:
                            self.db.execute("DELETE FROM execution_leases WHERE job_id=? AND expired=0", (row["id"],))
                    if state != row["state"] or attempt != row["attempt"]:
                        self._event(row["id"], "state", {"state": state, "detail": detail, "attempt": attempt})
                    if _json(metrics) != row["metrics"] or attempt != row["attempt"] and metrics:
                        self._event(row["id"], "metrics", {"metrics": metrics, "attempt": attempt})
                    if (report.get("resume_after_reboot") is True and state == "interrupted"
                            and (row["state"] not in TERMINAL or resume)
                            and execution and execution["stopped_confirmed"]
                            and command_ack == row["command_id"] and row["action"] not in ("stop", "cancel")):
                        spec = json.loads(row["spec"])
                        if spec.get("resume_supported") is not False and not self._project_is_deleted(spec):
                            # Persist permission for the next attempt with the interruption and its ACK.
                            self._issue_command(self._find_job(row["id"]), "resume", reason="node_reboot")
                    elif (state == "interrupted" and row["state"] not in TERMINAL and not leased
                          and execution and execution["stopped_confirmed"] and command_ack == row["command_id"]
                          and row["action"] not in ("stop", "cancel")
                          and (report.get("reboot_interrupted") is True or detail in (
                              "节点重启后训练中断，算法未配置续训入口",
                              "节点重启后训练中断，缺少校验通过的本地检查点"))):
                        self._recover_reboot(self._find_job(row["id"]))
                else:
                    # Consume stale state too, preventing an endless resend loop.
                    self.db.execute("UPDATE jobs SET seq=? WHERE id=?", (seq, row["id"]))
                    self._event(row["id"], "ignored_report", {"state": state, "attempt": attempt, "seq": seq})
                ack[row["id"]] = seq
            effective = json.loads(_json(snapshot))
            compute = self._compute_policy(node_id)
            if compute:
                apply_compute(effective, compute)
                if compute["mode"] == "drain_release":
                    self._advance_release_queue(node_id, compute, effective, finished_running)
            self._policy_handoffs(node_id, effective)
            self._assign()
            jobs = []
            for owned in self.db.execute(f"SELECT id FROM job_summaries WHERE node_id=? AND {PENDING_SQL} ORDER BY created,id", (node_id,)).fetchall():
                row = self._find_job(owned["id"])
                spec = json.loads(row["spec"])
                planning = spec.get("planning", {})
                seconds = planning.get("lease_seconds")
                capabilities = snapshot.get("capabilities", [])
                if seconds and execution_lease.CAPABILITY not in capabilities:
                    continue
                if execution_lease.RESTART_CAPABILITY not in capabilities:
                    if planning.get("restart_on_loss"):
                        continue
                    planning.pop("restart_on_loss", None)
                resume = (json.loads(row["resume_checkpoint"]) if row["resume_checkpoint"]
                          else self._adopt_queued_checkpoint(row, spec, capabilities))
                if resume and resume.get("adapter") and resume["adapter"] not in capabilities:
                    continue
                jobs.append({"id": row["id"], "spec": spec, "generation": row["generation"],
                             "attempt": max(1, row["attempt"]), "resume_checkpoint": resume,
                             "timing": json.loads(row["timing"]) if row["timing"] else None,
                             "command_id": row["command_id"], "action": row["action"] if row["command_id"] > row["command_ack"] else None})
                if seconds:
                    jobs[-1]["lease_granted"] = self._renew_lease(row, seconds, lease_requests.get(row["id"]))
            mode = self.db.execute("SELECT mode FROM nodes WHERE id=?", (node_id,)).fetchone()[0]
            capabilities = snapshot.get("capabilities", [])
            deployments = [dict(row) for row in self.db.execute("""
                SELECT d.digest,p.size,p.project_id,p.bundle_id,d.revision,
                       CASE WHEN p.deleted_at IS NULL THEN 'install' ELSE 'delete' END AS action
                FROM project_deployments d JOIN projects p ON p.digest=d.digest
                WHERE d.node_id=? AND d.status NOT IN ('installed','failed','deleted','delete_failed')
                  AND (CASE WHEN p.deleted_at IS NULL THEN ? ELSE ? END)
                ORDER BY p.deleted_at IS NULL,d.updated LIMIT 100
            """, (node_id, 'project-bundle-v1' in capabilities, 'project-delete-v1' in capabilities))]
            response = {"jobs": jobs, "mode": mode, "ack": ack, "catalog_protocol": 1,
                        "project_deployments": deployments, 'hub_urls': self.center_addresses()}
            response["controller_agent"] = self.autonomy.summary()
            if NODE_POLICY_CAPABILITY in capabilities:
                response["resource_policy"] = self._node_resource_policy(node_id)
            if "dynamic-compute-v1" in capabilities:
                # The queue belongs to Center. Existing Workers receive the
                # established drain/release protocol, including across restarts.
                policy = self._compute_policy(node_id)
                response["compute_policy"] = (dict(policy, mode="drain")
                                              if policy and policy["mode"] == "drain_release" else policy)
            if "execution-state-v1" in capabilities:
                response["execution_protocol"] = 1
                response["native_checkpoint_backups"] = True
                response["retired"] = []
                for job_id, generation, state in self.db.execute(
                        "SELECT o.job_id,o.generation,j.state FROM execution_owners o JOIN jobs j ON j.id=o.job_id "
                        "WHERE o.node_id=? AND o.last_attempt IS NOT NULL", (node_id,)):
                    retired = {"id": job_id, "generation": generation}
                    if state in ("succeeded", "canceled"):
                        retired["finished"] = True
                    response["retired"].append(retired)
            return response

    @staticmethod
    def _project_digest(value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise APIError(400, "Project digest must be 64 lowercase hexadecimal characters")
        return value

    @contextmanager
    def _project_upload_guard(self, upload_id):
        # Serialize retries for this file, not node heartbeats or other uploads.
        with self.lock:
            entry = self.project_upload_locks.setdefault(upload_id, {"lock": threading.Lock(), "users": 0})
            entry["users"] += 1
        try:
            with entry["lock"]:
                yield
        finally:
            with self.lock:
                entry["users"] -= 1
                if not entry["users"]:
                    del self.project_upload_locks[upload_id]

    def project_upload(self, payload):
        """Resumable admin upload; the final ZIP identity is computed by the server."""
        from .harness_project import read_bundle
        upload_id = _identifier(payload.get("upload_id"), "upload_id")
        size = _integer(payload.get("size"), "size", 1, MAX_PROJECT_SIZE)
        offset = _integer(payload.get("offset"), "offset", 0, size)
        expected = payload.get("sha256")
        if expected is not None:
            self._project_digest(expected)
        encoded = payload.get("data")
        if not isinstance(encoded, str) or len(encoded) > ((MAX_CHUNK + 2) // 3) * 4:
            raise APIError(400, "Project chunk exceeds 512 KiB")
        try:
            block = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise APIError(400, "Project data must be base64") from error
        if len(block) > MAX_CHUNK or offset + len(block) > size:
            raise APIError(400, "Project chunk exceeds declared size")
        with self._project_upload_guard(upload_id):
            with self.transaction():
                row = self.db.execute("SELECT * FROM project_uploads WHERE id=?", (upload_id,)).fetchone()
                if row and (row["size"] != size or row["digest"] != expected):
                    raise APIError(409, "upload_id already identifies another upload")
                if row and row["completed_digest"]:
                    project = self.db.execute("SELECT * FROM projects WHERE digest=?", (row["completed_digest"],)).fetchone()
                    if project["deleted_at"] is not None:
                        raise APIError(409, "This upload belongs to a deleted project; start a new import/upload")
                    return {"offset": size, "complete": True, "project": dict(project)}
                self.db.execute("INSERT OR IGNORE INTO project_uploads VALUES (?,?,?,NULL)", (upload_id, size, expected))
                partial = safe_child(self.root, f"project-partials/{upload_id}.part")
                partial.parent.mkdir(parents=True, exist_ok=True)
                current = partial.stat().st_size if partial.exists() else 0
                if not (offset == 0 and not block) and offset != current:
                    return {"offset": current, "complete": False}
                if block:
                    with partial.open("ab") as stream:
                        stream.write(block)
                        stream.flush()
                        os.fsync(stream.fileno())
                    current += len(block)
                if current < size:
                    return {"offset": current, "complete": False}
            # These streaming checks may take minutes for a large dataset. The
            # SQLite transaction and the coordinator lock have already ended.
            digest = sha256_file(partial)
            if expected is not None and digest != expected:
                partial.unlink()
                raise APIError(422, "Project checksum mismatch; upload restarts at byte 0")
            try:
                manifest = read_bundle(partial)
            except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile) as error:
                partial.unlink()
                raise APIError(422, "Invalid external harness project bundle: " + str(error)[:300]) from error
            final = safe_child(self.root, f"projects/{digest}.zip")
            final.parent.mkdir(parents=True, exist_ok=True)
            with self.transaction():
                pending = self.db.execute("SELECT 1 FROM project_deployments d JOIN projects p ON p.digest=d.digest WHERE p.bundle_id=? AND p.deleted_at IS NOT NULL AND d.status!='deleted'", (manifest.get("bundle_id", ""),)).fetchone()
                if pending:
                    partial.unlink(missing_ok=True)
                    raise APIError(409, "Wait for all workers to finish deleting this snapshot before importing it again")
                deleted = self.db.execute("SELECT deleted_at FROM projects WHERE digest=?", (digest,)).fetchone()
                if deleted and deleted["deleted_at"] is not None:
                    pending = self.db.execute("SELECT 1 FROM project_deployments WHERE digest=? AND status!='deleted'", (digest,)).fetchone()
                    if pending:
                        partial.unlink(missing_ok=True)
                        raise APIError(409, "Wait for all workers to finish deleting this project before importing the identical bundle again")
                    self.db.execute("UPDATE projects SET deleted_at=NULL,cleanup_error='',auto_archived=0,created=? WHERE digest=?", (now(), digest))
                os.replace(partial, final)
                self.db.execute("INSERT OR IGNORE INTO projects(digest,project_id,name,size,created,bundle_id) VALUES (?,?,?,?,?,?)", (digest, manifest["project_id"], manifest["name"], size, now(), manifest.get("bundle_id", "")))
                self.db.execute("UPDATE project_uploads SET completed_digest=? WHERE id=?", (digest, upload_id))
                project = self.db.execute("SELECT * FROM projects WHERE digest=?", (digest,)).fetchone()
                return {"offset": size, "complete": True, "project": dict(project)}

    def project_deploy(self, payload):
        digest = self._project_digest(payload.get("digest"))
        node_ids = payload.get("node_ids")
        if not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 100 or any(not isinstance(item, str) for item in node_ids):
            raise APIError(400, "Select 1-100 worker node IDs")
        with self.transaction():
            if not self.db.execute("SELECT 1 FROM projects WHERE digest=? AND deleted_at IS NULL", (digest,)).fetchone():
                raise APIError(404, "Upload this project before deploying")
            for node_id in set(node_ids):
                row = self.db.execute("SELECT snapshot FROM nodes WHERE id=?", (node_id,)).fetchone()
                if row is None:
                    raise APIError(404, "Unknown worker " + node_id)
                if "project-bundle-v1" not in json.loads(row["snapshot"]).get("capabilities", []):
                    raise APIError(409, "Worker " + node_id + " must be upgraded and connected once before automatic project delivery")
            timestamp = now()
            self.db.execute('UPDATE projects SET last_deployed=? WHERE digest=?', (timestamp, digest))
            for node_id in set(node_ids):
                self.db.execute("INSERT INTO project_deployments VALUES (?,?,1,'queued','',?) ON CONFLICT(digest,node_id) DO UPDATE SET revision=revision+1,status='queued',detail='',updated=excluded.updated", (digest, node_id, timestamp))
        return {"digest": digest, "node_ids": sorted(set(node_ids)), "status": "queued"}

    def project_restore(self, payload):
        digest = self._project_digest(payload.get('digest'))
        with self.transaction():
            project = self.db.execute('SELECT * FROM projects WHERE digest=?', (digest,)).fetchone()
            if project is None or not project['auto_archived']:
                raise APIError(404, 'Unknown archived project')
            if self.db.execute("SELECT 1 FROM project_deployments d JOIN projects p ON p.digest=d.digest "
                               "WHERE p.bundle_id=? AND p.deleted_at IS NOT NULL AND d.status!='deleted'",
                               (project['bundle_id'],)).fetchone():
                raise APIError(409, '请等待所有节点完成旧部署清理后再恢复项目')
            if archive_signature(self.root, digest)[2] != project['size']:
                raise APIError(409, '项目归档文件大小已变化')
            self.db.execute("UPDATE projects SET deleted_at=NULL,cleanup_error='',auto_archived=0,created=? WHERE digest=?",
                            (now(), digest))
        return {'digest': digest, 'status': 'restored'}

    def _project_is_deleted(self, spec):
        bundle_id = spec.get("project_bundle_id")
        return bool(bundle_id and self.db.execute(
            "SELECT 1 FROM projects WHERE bundle_id=? AND deleted_at IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM projects WHERE bundle_id=? AND deleted_at IS NULL)",
            (bundle_id, bundle_id)).fetchone())

    def project_delete(self, payload, *, retire=None):
        """Hide immediately and retain a durable per-worker cleanup tombstone."""
        digest = self._project_digest(payload.get("digest"))
        if not isinstance(payload.get("retry", False), bool):
            raise APIError(400, "retry must be a boolean")
        with self.transaction():
            project = self.db.execute("SELECT * FROM projects WHERE digest=?", (digest,)).fetchone()
            if project is None:
                raise APIError(404, "Unknown project")
            bundle_id = project["bundle_id"]
            if not bundle_id:
                from .harness_project import read_bundle
                bundle_id = read_bundle(safe_child(self.root, f"projects/{digest}.zip"))["bundle_id"]
                self.db.execute("UPDATE projects SET bundle_id=? WHERE digest=?", (bundle_id, digest))
            # Different ZIP encodings may name the same installed snapshot. Its
            # packages share a lifecycle, so no alias can redeploy a deleted copy.
            aliases = [row[0] for row in self.db.execute("SELECT digest FROM projects WHERE bundle_id=? AND (? IS NULL OR deleted_at IS NOT NULL)", (bundle_id, project['deleted_at']))]
            if retire is not None:
                cutoff, archives = retire
                active_aliases = {row[0] for row in self.db.execute(
                    "SELECT digest FROM projects WHERE bundle_id=? AND deleted_at IS NULL", (bundle_id,))}
                if (project['deleted_at'] is not None or active_aliases != archives.keys()
                        or not eligible_bundles(self.db, cutoff, bundle_id=bundle_id)
                        or any(archive_signature(self.root, key) != signature for key, signature in archives.items())):
                    raise APIError(409, "Project usage or archive changed during maintenance; retry next pass")
            elif project['deleted_at'] is None:
                for row in self.db.execute(f"SELECT id FROM job_summaries WHERE {PENDING_SQL} "
                                           "AND json_extract(spec,'$.project_bundle_id')=? LIMIT 1", (bundle_id,)):
                    raise APIError(409, "Stop or cancel this project's active experiments and wait for worker acknowledgement before deleting: " + row["id"])
            timestamp = now()
            for alias in aliases:
                changed = self.db.execute("UPDATE projects SET deleted_at=?,auto_archived=? WHERE digest=? AND deleted_at IS NULL",
                                          (timestamp, int(retire is not None), alias)).rowcount
                if changed:
                    self.db.execute("UPDATE project_deployments SET revision=revision+1,status='delete_pending',detail='Waiting for worker cleanup; offline workers retry on reconnect. Older workers need an upgrade.',updated=? WHERE digest=?", (timestamp, alias))
                elif payload.get("retry"):
                    self.db.execute("UPDATE project_deployments SET revision=revision+1,status='delete_pending',detail='Cleanup retry requested',updated=? WHERE digest=? AND status='delete_failed'", (timestamp, alias))
            deployments = [dict(row) for row in self.db.execute(
                "SELECT d.digest,d.node_id,d.revision,d.status,d.detail,d.updated FROM project_deployments d JOIN projects p ON p.digest=d.digest WHERE p.bundle_id=? AND p.deleted_at IS NOT NULL ORDER BY d.node_id,d.digest", (bundle_id,))]
        # Commit deletion intent before unlinking any copy. Replays and Hub
        # restart finish interrupted controller cleanup without reviving a file.
        self._cleanup_project_archives(aliases)
        with self.lock:
            errors = [row[0] for row in self.db.execute("SELECT cleanup_error FROM projects WHERE bundle_id=? AND cleanup_error!=''", (bundle_id,))]
        return {"digest": digest, "deleted": True, "cleanup_pending": bool(errors) or any(item["status"] != "deleted" for item in deployments),
                "deployments": deployments, "controller_cleanup_error": "; ".join(errors)}

    def _cleanup_project_archives(self, digests=None):
        with self.lock:
            rows = list(self.db.execute("SELECT digest,auto_archived FROM projects WHERE deleted_at IS NOT NULL"))
            for row in rows:
                digest = row["digest"]
                if digests is not None and digest not in digests:
                    continue
                error = ""
                try:
                    if not row['auto_archived']:
                        owned_path(self.root, f"projects/{digest}.zip").unlink(missing_ok=True)
                    # Local import ZIPs are owned build products; source paths
                    # and editable import drafts are never deletion targets.
                    for state_file in (self.root / "imports").glob("*/state.json"):
                        state = read_json(state_file, {})
                        # Saving an unpublished import draft sets project=None.
                        if (state.get("project") or {}).get("digest") != digest:
                            continue
                        for archive in state_file.parent.glob("bundle-*.zip"):
                            safe_child(self.root, archive.relative_to(self.root).as_posix()).unlink(missing_ok=True)
                except (OSError, ValueError) as failure:
                    error = str(failure)[:1000]
                self.db.execute("UPDATE projects SET cleanup_error=? WHERE digest=? AND deleted_at IS NOT NULL", (error, digest))

    def project_download(self, node_id, digest, offset):
        digest = self._project_digest(digest)
        offset = _integer(offset, "offset", 0, MAX_PROJECT_SIZE)
        with self.lock:
            row = self.db.execute("SELECT p.size FROM projects p JOIN project_deployments d ON p.digest=d.digest WHERE p.digest=? AND d.node_id=? AND p.deleted_at IS NULL", (digest, node_id)).fetchone()
            if row is None:
                raise APIError(403, "Project was not deployed to this node")
            if offset > row["size"]:
                raise APIError(400, "Offset exceeds project size")
            path = safe_child(self.root, f"projects/{digest}.zip")
            with path.open("rb") as stream:
                stream.seek(offset)
                block = stream.read(MAX_CHUNK)
            return {"data": base64.b64encode(block).decode("ascii"), "offset": offset + len(block), "size": row["size"]}

    def job(self, job_id):
        with self.lock:
            result = self._job(self._find_job(job_id))
            self._execution_public(result, full=True)
            result["execution_checkpoints"] = [{"attempt": row["attempt"], "generation": row["generation"],
                "manifest": json.loads(row["manifest"]), "received_at": row["received"]} for row in self.db.execute(
                "SELECT attempt,generation,manifest,received FROM execution_checkpoint_uploads WHERE job_id=? AND complete=1 ORDER BY received DESC LIMIT 20", (job_id,))]
            lease = self.db.execute(
                "SELECT seconds,epoch,deadline,granted,expired FROM execution_leases WHERE job_id=? AND generation=?",
                (job_id, result["generation"])).fetchone()
            owner = self.db.execute("SELECT last_seen FROM nodes WHERE id=?", (result["node_id"],)).fetchone()
            from .execution_control import portable_restart, restartable
            adapted = self._profile_grant(job_id, result["spec"]) if result["execution_checkpoints"] else None
            result["recovery"] = {
                "profile_checkpoint": adapted,
                "restart_after_reboot": restartable(result["spec"]) and not adapted,
                "can_rebind": portable_restart(result["spec"]) is not None,
                "fallback_seconds": self._fallback(job_id),
                "project_fallback_seconds": self._project_fallback(result["spec"]),
                "restrictions": recovery_restrictions(result["spec"]),
                "last_seen": owner["last_seen"] if owner else None,
                "lease": {"seconds": lease["seconds"], "granted": bool(lease["granted"]), "expired": bool(lease["expired"]),
                          "remaining_seconds": (max(0, math.ceil(lease["deadline"] - time.monotonic()))
                                                if lease["epoch"] == self.lease_epoch and not lease["expired"] else None)}
                          if lease else None,
            }
            self._attach_record_tags([result], "job")
            events = list(self.db.execute("SELECT * FROM events WHERE job_id=? ORDER BY event_id DESC LIMIT 200", (job_id,)))
            result["events"] = [{**dict(row), "data": json.loads(row["data"])} for row in reversed(events)]
            result["artifacts"] = [dict(row) for row in self.db.execute("SELECT name,size,sha256,uploaded FROM artifacts WHERE job_id=? ORDER BY name,uploaded", (job_id,))]
            result["time"] = now()
            result.update(self.result_details(job_id))
            return result

    def _archive_paths(self, job_id, digest):
        # The storage keys are validated identifiers, never client file names.
        partial = safe_child(self.root, f"partials/{job_id}/{digest}.part")
        final = safe_child(self.root, f"archives/{job_id}/{digest}")
        return partial, final

    def upload(self, node_id, payload):
        _object(payload, "request")
        job_id = _identifier(payload.get("job_id"))
        digest, name = payload.get("sha256"), payload.get("name")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise APIError(400, "sha256 must be 64 lowercase hexadecimal characters")
        if not isinstance(name, str) or len(name) > 1024 or any(ord(c) < 32 for c in name):
            raise APIError(400, "Invalid artifact name")
        safe_child(self.root, name)  # Validate traversal and symlinks without creating it.
        size = _integer(payload.get("size"), "size", 0, 16 * 1024**4)
        offset = _integer(payload.get("offset"), "offset", 0, size)
        data = payload.get("data")
        if not isinstance(data, str) or len(data) > ((MAX_CHUNK + 2) // 3) * 4:
            raise APIError(400, "Upload chunk exceeds 512 KiB")
        try:
            block = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as error:
            raise APIError(400, "data must be valid base64") from error
        if len(block) > MAX_CHUNK or offset + len(block) > size:
            raise APIError(400, "Chunk exceeds declared size")
        # Hashing a large completed checkpoint must not hold the controller-wide
        # transaction/lock and block result receipts, heartbeats or commands.
        with self._project_upload_guard("artifact:" + job_id + ":" + digest):
            with self.transaction():
                self._archive_owner(job_id, node_id)
                partial, final = self._archive_paths(job_id, digest)
                existing = self.db.execute("SELECT size FROM uploads WHERE job_id=? AND sha256=?", (job_id, digest)).fetchone()
                if existing and existing["size"] != size:
                    raise APIError(409, "The same hash was declared with a different size")
                self.db.execute("INSERT OR IGNORE INTO uploads VALUES (?,?,?)", (job_id, digest, size))
            if final.exists():
                if final.stat().st_size != size:
                    raise APIError(409, "Archived size disagrees with request")
                with self.transaction():
                    self.db.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?,?,?,?)", (job_id, name, digest, size, now()))
                return {"offset": size, "complete": True}
            partial.parent.mkdir(parents=True, exist_ok=True)
            current = partial.stat().st_size if partial.exists() else 0
            if current > size:
                partial.unlink()
                current = 0
            query = offset == 0 and not block
            if not query and offset != current:
                return {"offset": current, "complete": False}
            if block:
                with partial.open("ab") as stream:
                    stream.write(block)
                    stream.flush()
                    os.fsync(stream.fileno())
                current += len(block)
            elif size == 0 and not partial.exists():
                partial.touch()
            if current < size:
                return {"offset": current, "complete": False}
            if sha256_file(partial) != digest:
                partial.unlink()
                # Keep the declaration, but allow re-upload from byte zero.
                raise APIError(422, "SHA256 verification failed; upload restarts at offset 0")
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(partial, final)
            with self.transaction():
                self.db.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?,?,?,?)", (job_id, name, digest, size, now()))
                self._event(job_id, "artifact", {"name": name, "sha256": digest, "size": size})
            return {"offset": size, "complete": True}

    def artifact(self, job_id, digest):
        _identifier(job_id)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise APIError(400, "Invalid sha256")
        with self.lock:
            self._find_job(job_id)
            row = self.db.execute("SELECT size FROM artifacts WHERE job_id=? AND sha256=? LIMIT 1", (job_id, digest)).fetchone()
            _, path = self._archive_paths(job_id, digest)
            if row is None or not path.is_file():
                raise APIError(404, "Artifact not found")
            return path

    def results_csv(self):
        def flatten(value, prefix, result):
            if isinstance(value, dict):
                for key, item in value.items():
                    flatten(item, prefix + "." + str(key), result)
            else:
                result[prefix] = _json(value) if isinstance(value, list) else value

        def cell(value):
            # Spreadsheet clients interpret leading =,+,-,@ as formulas.
            if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
                return "'" + value
            return value

        with self.lock:
            rows = []
            timing_fields = ["started_at", "finished_at", "elapsed_seconds", "observed_at", "complete"]
            fields = ["id", "name", "algorithm", "group", "metric_protocol", "node_id", "state", "attempt", "updated", "result_verification"]
            fields += ["timing." + key for key in timing_fields]
            extra = set()
            for record in self.db.execute("SELECT * FROM jobs ORDER BY created,id"):
                job = self._job(record)
                result = {key: job.get(key, job["spec"].get(key, "")) for key in fields}
                result["result_verification"] = _json({str(row["attempt"]) + ":" + row["experiment_id"]: row["independent"]
                    for row in self.db.execute("SELECT attempt,experiment_id,independent FROM experiment_results WHERE job_id=?", (job["id"],))})
                for key in timing_fields:
                    result["timing." + key] = job["timing"][key] if job["timing"] is not None else ""
                flatten(job["spec"]["params"], "params", result)
                flatten(job["metrics"], "metrics", result)
                extra.update(set(result) - set(fields))
                rows.append(result)
            fields += sorted(extra)
            stream = io.StringIO(newline="")
            writer = csv.writer(stream)
            writer.writerow([cell(field) for field in fields])
            for row in rows:
                writer.writerow([cell(row.get(field, "")) for field in fields])
            return stream.getvalue().encode("utf-8-sig")


class CenterHTTPServer(ThreadingHTTPServer):
    """Bound connection handlers; rejected work has not entered a Hub operation."""
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        # Windows SO_REUSEADDR lets two workspaces listen on the same port,
        # delivering health probes/worker traffic to an indeterminate owner.
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, address, handler, *, max_request_threads=64):
        self.request_slots = threading.BoundedSemaphore(max_request_threads)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                b"Retry-After: 1\r\nConnection: close\r\n\r\n")
                request.shutdown(socket.SHUT_WR)
                # Closing with unread request headers can replace the 503 with
                # a TCP reset on Windows. Drain a bounded amount after FIN;
                # never parse or route an overloaded request.
                request.settimeout(.05)
                remaining = 64 * 1024
                while remaining:
                    received = request.recv(min(8192, remaining))
                    if not received:
                        break
                    remaining -= len(received)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()


def make_server(hub, host="127.0.0.1", port=8765, *, max_request_threads=64):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ExperimentManager/0.2"

        def log_message(self, fmt, *args):
            # Default logs include no request headers or bearer tokens.
            if os.environ.get("EXPMAN_HTTP_LOG") == "1":
                super().log_message(fmt, *args)

        def log_error(self, fmt, *args):
            super().log_message(fmt, *args)

        def _bytes(self, data, content_type="application/json; charset=utf-8", status=200, disposition=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if self.path.split("?", 1)[0].startswith(("/mobile/", "/mobile-access")) or self.path == "/mobile":
                self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; "
                                 "script-src 'self'; style-src 'self'; img-src 'self'; "
                                 "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            self.wfile.write(data)

        def _send(self, result, status=200):
            self._bytes(_json(result).encode("utf-8"), status=status)

        def _body(self):
            if self.headers.get("Transfer-Encoding"):
                raise APIError(400, "Chunked HTTP request bodies are not supported")
            length = self.headers.get("Content-Length", "")
            if not length.isdigit() or int(length) > MAX_BODY:
                raise APIError(413, "A JSON body of at most 2 MiB is required")
            if self.headers.get_content_type() != "application/json":
                raise APIError(415, "Content-Type must be application/json")
            data = self.rfile.read(int(length))
            if len(data) != int(length):
                raise APIError(400, "Incomplete request body")
            try:
                def invalid_constant(_):
                    raise ValueError("Non-finite JSON numbers are not allowed")
                return _object(json.loads(data.decode("utf-8"), parse_constant=invalid_constant), "request")
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise APIError(400, "Invalid JSON") from error

        def _route(self):
            url = urlsplit(self.path)
            path = url.path
            mobile_files = {"/mobile": "mobile/index.html", "/mobile/": "mobile/index.html",
                            "/mobile/mobile.js": "mobile/mobile.js", "/mobile/model.js": "mobile/model.js",
                            "/mobile/mobile.css": "mobile/mobile.css", "/mobile-access": "mobile/access.html",
                            "/mobile/access.js": "mobile/access.js", "/mobile/connect.css": "mobile/connect.css",
                            "/mobile/favicon.ico": "mobile/favicon.ico", "/mobile/icon.svg": "mobile/icon.svg",
                            "/mobile/icon-180.png": "mobile/icon-180.png", "/mobile/icon-192.png": "mobile/icon-192.png",
                            "/mobile/icon-512.png": "mobile/icon-512.png"}
            if self.command == "GET" and path in mobile_files:
                static = Path(__file__).parent / "static" / mobile_files[path]
                content_type = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                                ".css": "text/css; charset=utf-8", ".ico": "image/vnd.microsoft.icon",
                                ".svg": "image/svg+xml", ".png": "image/png"}[static.suffix]
                self._bytes(static.read_bytes(), content_type)
                return
            if self.command == "GET" and path in ("/", "/runtime.js", "/app.js", "/delivery.js", "/compute.js", "/compute.css", "/autonomy.js", "/autonomy.css", "/records.js", "/templates.js", "/projects.js", "/connections.js", "/workspace.css", "/timing.js", "/style.css", "/theme.css", "/theme.js", "/favicon.ico"):
                filename = {"/": "index.html", "/runtime.js": "runtime.js", "/app.js": "app.js", "/delivery.js": "delivery.js", "/compute.js": "compute.js", "/compute.css": "compute.css", "/autonomy.js": "autonomy.js", "/autonomy.css": "autonomy.css", "/records.js": "records.js", "/templates.js": "templates.js", "/projects.js": "projects.js", '/connections.js': 'connections.js', '/workspace.css': 'workspace.css', "/timing.js": "timing.js", "/style.css": "style.css", "/theme.css": "theme.css", "/theme.js": "theme.js", "/favicon.ico": "favicon.ico"}[path]
                static = Path(__file__).parent / "static" / filename
                if not static.is_file():
                    raise APIError(404, "Web interface files have not been installed")
                content_type = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".ico": "image/vnd.microsoft.icon"}[static.suffix]
                self._bytes(static.read_bytes(), content_type)
                return
            if path == "/mcp":
                from .agent_mcp import validate_http
                validate_http(self.headers)
                if self.command != "POST":
                    raise APIError(405, "MCP uses POST JSON-RPC; SSE is not provided")
            if not path.startswith("/api/") and path != "/mcp":
                raise APIError(404, "Not found")
            local_center = path.startswith('/api/local/centers/')
            if hub.center_state['mode'] == 'replica' and not local_center and path not in ('/api/centers/identity', '/api/health'):
                if path.startswith('/api/local/'):
                    raise APIError(403, '同步 Center 可上传项目包；文件夹导入请在调度主控操作')
                link = hub.center_state['upstream']
                authorization = self.headers.get('Authorization', '')
                remote_token = authorization[7:] if authorization.startswith('Bearer ') else ''
                if secrets.compare_digest(remote_token, hub.config['admin_token']):
                    remote_token = link['token']
                data = _json(self._body()).encode() if self.command == 'POST' else None
                try:
                    response = open_remote(link['hub_url'] + self.path, remote_token, data=data, method=self.command)
                except urllib.error.HTTPError as error:
                    self._bytes(error.read(MAX_BODY), status=error.code)
                    return
                except OSError:
                    if self.command != 'GET' or path not in ('/api/state', '/api/job', '/api/matrices', '/api/tags',
                            '/api/matrices/item', '/api/results.csv', '/api/matrices/report.md', '/api/artifact'):
                        raise APIError(503, '调度主控暂时离线，本地副本可查看；恢复连接后再操作')
                else:
                    with response:
                        self.send_response(response.status)
                        for name in ('Content-Type', 'Content-Length', 'Content-Disposition'):
                            if response.headers.get(name):
                                self.send_header(name, response.headers[name])
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Content-Type-Options', 'nosniff')
                        self.end_headers()
                        for block in iter(lambda: response.read(512 * 1024), b''):
                            self.wfile.write(block)
                    return
            if path == "/mcp" or path.startswith("/api/agent/"):
                from .agent_mcp import dispatch, http_request
                with hub.update_request(), hub.lock:
                    if path == "/mcp":
                        actor = hub.autonomy.gateway.authenticate(self.headers.get("Authorization"))
                        result = dispatch(hub, self._body(), actor)
                        if result is None:
                            self._bytes(b"", status=202)
                        else:
                            self._send(result)
                    else:
                        self._send(http_request(hub, self.headers.get("Authorization"), self.command, path,
                            self._body() if self.command == "POST" else None, parse_qs(url.query)))
                return
            if path.startswith("/api/mobile/") and path not in ("/api/mobile/devices", "/api/mobile/revoke", "/api/mobile/renew"):
                query = parse_qs(url.query)
                identities = query.get("id", [])
                if path == "/api/mobile/job" and len(identities) != 1:
                    raise APIError(400, "Exactly one id query parameter is required")
                payload = self._body() if self.command == "POST" else None
                with hub.update_request():
                    self._send(hub.mobile_request(self.headers.get("Authorization"), self.command, path,
                                                 payload, identities[0] if identities else None, query))
                return
            role, node_id = hub.authenticate(self.headers.get("Authorization"))
            required_role = "node" if path in ("/api/sync", "/api/node-catalog", "/api/host/sync", "/api/upload", "/api/node-info", "/api/projects/download",
                "/api/results", "/api/delivery/poll", "/api/delivery/report", "/api/evidence/upload",
                "/api/execution/checkpoints", "/api/execution/checkpoints/download") else "admin"
            center_routes = ('/api/centers/identity', '/api/centers/snapshot', '/api/centers/file',
                             '/api/centers/handoff', '/api/centers/register')
            if role == 'center' and (path.startswith('/api/local/') or path in
                    ('/api/centers/enroll', '/api/centers/revoke', '/api/update-status', '/api/health')):
                raise APIError(403, '请在主控本机管理连接凭证或软件生命周期')
            if path in center_routes and role not in ('admin', 'center'):
                raise APIError(403, '需要主控凭证')
            if path not in center_routes and role != required_role and not (role == 'center' and required_role == 'admin'):
                raise APIError(403, "Token does not have permission for this endpoint")
            if path.startswith("/api/local/"):
                from .project_import import is_loopback
                if not is_loopback(self.client_address[0]):
                    raise APIError(403, "Local folders are accessible only from this controller computer; upload a project ZIP remotely")
            query = parse_qs(url.query)
            def parameter(name):
                values = query.get(name, [])
                if len(values) != 1:
                    raise APIError(400, f"Exactly one {name} query parameter is required")
                return values[0]
            if self.command == "GET":
                if path == '/api/local/desktop/settings':
                    from .desktop import controller_preferences
                    self._send(controller_preferences(hub.root))
                elif path in ('/api/centers/identity', '/api/local/centers/status'):
                    info = hub.center_info()
                    if path.startswith('/api/local/'):
                        from .pairing import address_candidates
                        info['addresses'] = address_candidates(self.server.server_address[1])
                    self._send(info)
                elif path == '/api/centers/snapshot':
                    self._send(hub.center_snapshot())
                elif path == '/api/centers/file':
                    self._send(hub.center_file(parameter('key'), int(parameter('offset'))))
                elif path == "/api/mobile/devices":
                    self._send(hub.mobile_devices())
                elif path == "/api/local/imports":
                    self._send(hub.project_imports().listing())
                elif path == "/api/local/imports/item":
                    self._send(hub.project_imports().item(parameter("id")))
                elif path == "/api/ai/settings":
                    self._send(hub.ai_settings())
                elif path == "/api/node-info":
                    self._send({"node_id": node_id, "paired": True, "hub_version": __version__,
                        "capabilities": [result_protocol.CAPABILITY, result_protocol.EVIDENCE_CAPABILITY, result_protocol.MIGRATION_CAPABILITY, "node-catalog-v1"]})
                elif path == "/api/projects/download":
                    offset = parameter("offset")
                    if not offset.isdigit():
                        raise APIError(400, "offset must be nonnegative integer")
                    self._send(hub.project_download(node_id, parameter("digest"), int(offset)))
                elif path == "/api/setup-info":
                    from .pairing import address_candidates
                    self._send({"addresses": address_candidates(self.server.server_address[1])})
                elif path == "/api/health":
                    self._send(hub.health())
                elif path == "/api/state":
                    self._send(hub.state(summary=True))
                elif path == "/api/update-status":
                    self._send(hub.update_status())
                elif path == "/api/job":
                    self._send(hub.job(parameter("id")))
                elif path == "/api/transfers/request":
                    self._send(hub.transfer_request(parameter("id")))
                elif path == "/api/results.csv":
                    self._bytes(hub.results_csv(), "text/csv; charset=utf-8", disposition='attachment; filename="results.csv"')
                elif path == "/api/matrices":
                    self._send(hub.matrices())
                elif path == "/api/tags":
                    self._send(hub.record_tags())
                elif path == "/api/matrices/item":
                    self._send(hub.matrix_item(parameter("id")))
                elif path == "/api/matrices/report.md":
                    identity = parameter("id")
                    self._bytes(hub.matrix_report(identity), "text/markdown; charset=utf-8",
                                disposition=f'attachment; filename="matrix-{identity}.md"')
                elif path == "/api/artifact":
                    artifact = hub.artifact(parameter("job_id"), parameter("sha256"))
                    # Stream checkpoints without loading the whole file into RAM.
                    with artifact.open("rb") as stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                        self.send_header("Content-Disposition", f'attachment; filename="{artifact.name}"')
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.end_headers()
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            self.wfile.write(block)
                else:
                    raise APIError(404, "Not found")
            elif self.command == "POST":
                payload = self._body()
                if path == '/api/local/desktop/settings':
                    from .desktop import controller_preferences
                    self._send(controller_preferences(hub.root, open_window=True))
                    return
                routes = {"/api/jobs": hub.submit, "/api/node-mode": hub.set_mode, "/api/action": hub.action,
                          "/api/host/sync": lambda p: host_control.sync(hub, node_id, p),
                          "/api/tags/save": hub.tag_save, "/api/tags/delete": hub.tag_delete,
                          "/api/tags/assign": hub.tag_assign,
                          '/api/node-rename': hub.rename_node,
                          '/api/centers/enroll': hub.center_enroll, '/api/centers/revoke': hub.center_revoke,
                          '/api/centers/register': lambda p: hub.center_register(node_id, p),
                          '/api/centers/handoff': lambda p: hub.center_handoff(node_id, p),
                          '/api/local/centers/connect': hub.center_connect,
                          '/api/local/centers/rename': hub.center_rename,
                          '/api/local/centers/sync': hub.center_sync,
                          '/api/local/centers/promote': hub.center_promote,
                          "/api/mobile/devices": hub.mobile_enroll, "/api/mobile/revoke": hub.mobile_revoke,
                          "/api/mobile/renew": hub.mobile_renew,
                          "/api/node-policy": hub.set_node_policy,
                          "/api/compute-policy": hub.set_compute_policy,
                          "/api/execution/handoff": hub.request_handoff,
                          "/api/execution/fallback": hub.configure_fallback,
                          "/api/planning/queue": hub.set_queue_control,
                          "/api/planning/assist": hub.scheduling_assist,
                          "/api/execution/checkpoints": lambda p: hub.upload_execution_checkpoint(node_id, p),
                          "/api/execution/checkpoints/download": lambda p: hub.download_execution_checkpoint(node_id, p),
                          "/api/scheduling/preview": hub.scheduling_preview,
                          "/api/matrices/save": hub.matrix_save, "/api/matrices/preview": hub.matrix_preview,
                          "/api/matrices/start": hub.matrix_start, "/api/matrices/delete": hub.matrix_delete,
                          "/api/enroll": hub.enroll,
                          "/api/ai/settings": hub.ai_settings, "/api/ai/test": hub.ai_test,
                          "/api/projects/upload": hub.project_upload, "/api/projects/deploy": hub.project_deploy,
                          "/api/projects/delete": hub.project_delete, "/api/projects/restore": hub.project_restore,
                          "/api/results/verification": hub.verify_result, "/api/evidence/request": hub.request_evidence,
                          "/api/transfers/migrate": hub.migrate_uploads,
                          "/api/results": lambda p: hub.receive_result(node_id, p),
                          "/api/delivery/poll": lambda p: hub.delivery_poll(node_id, p),
                          "/api/delivery/report": lambda p: hub.delivery_report(node_id, p),
                          "/api/evidence/upload": lambda p: hub.upload_evidence(node_id, p),
                          "/api/sync": lambda p: hub.sync(node_id, p), "/api/node-catalog": lambda p: node_catalog.receive(hub, node_id, p),
                          "/api/upload": lambda p: hub.upload(node_id, p)}
                if path.startswith("/api/local/imports/"):
                    imports = hub.project_imports()
                    routes.update({"/api/local/imports/start": imports.start,
                                   "/api/local/imports/browse": imports.browse,
                                   "/api/local/imports/save": imports.save,
                                   "/api/local/imports/assist": hub.import_assist,
                                   "/api/local/imports/test-metrics": imports.test_metrics,
                                   "/api/local/imports/publish": imports.publish})
                if path not in routes:
                    raise APIError(404, "Not found")
                with hub.update_request():
                    self._send(routes[path](payload))
            else:
                raise APIError(405, "Method not allowed")

        def _handle(self):
            self.connection.settimeout(30)
            try:
                try:
                    self._route()
                except APIError as error:
                    self._send({"error": str(error)}, error.status)
                except (ValueError, TypeError, OverflowError) as error:
                    self._send({"error": str(error)}, 400)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                    raise
                except Exception:
                    # Do not expose local paths, SQL, or credentials in HTTP errors.
                    self.log_error("Internal request error")
                    self._send({"error": "Internal service error; inspect local service state"}, 500)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                pass  # Peer may retry; persisted operations remain idempotent.

        do_GET = _handle
        do_POST = _handle

    server = CenterHTTPServer((host, port), Handler, max_request_threads=max_request_threads)
    server.hub = hub
    hub.autonomy.start()
    return server


def serve(root, host="127.0.0.1", port=8765):
    hub = Hub(root)
    server = make_server(hub, host, port)
    print(f"Experiment Manager: http://{host}:{server.server_address[1]}", flush=True)
    print(f"Admin token is stored in {hub.root / 'hub.json'}; never share it with workers.", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        hub.close()
