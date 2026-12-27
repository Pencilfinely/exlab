"""Independent resumable execution checkpoint lane; never produces result JSON."""
from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
import hashlib
import sqlite3
import stat
import threading
import zipfile

from . import common, worker_database, profile_checkpoint, scan_index
from .project_cleanup import owned_path
from .sdk import CHECKPOINT_INTERVAL_SECONDS
from .execution_control import CHUNK, MAX_CHECKPOINT, checkpoint


NATIVE_FILES = ("latest.pt", "progress.json", "selected.pt", "best.pt", "start.json",
                "execution_identity.json", "amplitude_readout.json")


def _open_native(path, flags):
    # A running container may replace a file between lstat and open.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _native_sources(output, attempt):
    folder = common.safe_child(output, f"work-attempt-{attempt}/run_output")
    if not folder.is_dir():
        return {}
    # Profile searches write one independent pair per immediate subdirectory.
    # Keep relative paths and the completed profiles' selection proofs.
    folders = [folder]
    for child in folder.iterdir():
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", child.name) and not child.is_symlink() and child.is_dir():
            folders.append(child)
            if len(folders) > 33:
                return {}
    sources = {}
    def include(base, name):
        path = common.safe_child(base, name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Native checkpoint requires regular files without hard links")
        sources[path] = (info.st_ino, info.st_size, info.st_mtime_ns)

    for base in folders:
        latest, progress = base / "latest.pt", base / "progress.json"
        if not latest.exists() or not progress.exists():
            continue
        for name in (*NATIVE_FILES, "selection.json"):
            include(base, name)
        if (latest not in sources or progress not in sources or not sources[latest][1]
                or sources[progress][1] > 1024 * 1024 or sources[latest][2] > sources[progress][2]):
            return {}
        if base != folder and base / "selected.pt" in sources:
            include(folder, base.name + "_validation.json")
    if sources:
        include(folder, "execution_identity.json")
        include(folder, "selection.json")
    return sources


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS execution_lane_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS execution_checkpoint_outbox (
            job_id TEXT NOT NULL, generation INTEGER NOT NULL, attempt INTEGER NOT NULL,
            sha256 TEXT NOT NULL, manifest TEXT NOT NULL, path TEXT NOT NULL,
            offset INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(job_id,generation,attempt,sha256));
    """)
    if "source_stamp" not in {row[1] for row in db.execute("PRAGMA table_info(execution_checkpoint_outbox)")}:
        db.execute("ALTER TABLE execution_checkpoint_outbox ADD COLUMN source_stamp TEXT")
    db.commit()


def telemetry(db):
    values = {key: json.loads(value) for key, value in db.execute("SELECT key,value FROM execution_lane_meta")}
    count, size = db.execute("SELECT COUNT(*),COALESCE(SUM(offset),0) FROM execution_checkpoint_outbox WHERE complete=0").fetchone()
    return {**values, "pending_checkpoints": count, "confirmed_pending_bytes": size}


def describe(agent, record):
    value = {"schema_version": 1, "generation": record.get("generation", 1), "attempt": record["attempt"],
             "ever_started": bool(record.get("ever_started")),
             "stopped_confirmed": bool(record.get("execution_stopped")) or (
                 record["state"] in ("paused", "interrupted", "canceled") and not record.get("ever_started")),
             "checkpoint": None, "progress": record.get("metrics", {}), "release": record.get("resource_release")}
    try:
        manifest = common.read_json(agent._output(record) / "checkpoint.json")
        if manifest:
            file = common.safe_child(agent._output(record), manifest["path"])
            value["checkpoint"] = checkpoint({**manifest, "size": file.stat().st_size})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return value


def adapter_folder(root, record):
    return owned_path(root, f"execution-cache/{record['id']}/restore-{record['generation']}")


def prepare_adapter(root, record):
    """Ship platform code alongside the verified download, never in user source."""
    from importlib import resources
    folder = adapter_folder(root, record)
    grant = record["resume_checkpoint"]
    if not profile_checkpoint.eligible(record["spec"]) or grant.get("adapter") != profile_checkpoint.CAPABILITY:
        raise ValueError("Unsupported automatic recovery")
    if common.read_json(folder / "grant.json") != grant:
        return None
    path = owned_path(folder, "checkpoint.zip")
    if not path.is_file() or common.sha256_file(path) != grant["sha256"]:
        (folder / "grant.json").unlink(missing_ok=True)
        return None
    for name in ("harness.py", "sdk.py", "profile_checkpoint.py"):
        owned_path(folder, name).write_bytes(resources.files("expman").joinpath(name).read_bytes())
    return folder


def _clear_adapter(root, job_id):
    cache = owned_path(root, f"execution-cache/{job_id}")
    for folder in cache.glob("restore-*"):
        if not re.fullmatch(r"restore-[0-9]+", folder.name):
            continue
        for name in ("checkpoint.zip", "checkpoint.partial", "grant.json", "sdk.py", "harness.py", "profile_checkpoint.py"):
            owned_path(cache, folder.name + "/" + name).unlink(missing_ok=True)


class ExecutionTransfer:
    def __init__(self, agent):
        self.root = agent.root
        self.config = agent.config
        self.write_lock = agent.db.write_lock
        self.storage_faults = agent.db.storage_faults
        self.stop = threading.Event()
        self.thread = None
        self.native_backups = False
        self.next_native_check = {}
        initialize(agent.db)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="execution-checkpoints", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    @staticmethod
    def _meta(db, key, value):
        encoded = json.dumps(value, allow_nan=False)
        previous = db.execute("SELECT value FROM execution_lane_meta WHERE key=?", (key,)).fetchone()
        if previous and previous[0] == encoded:
            return
        with db:
            db.execute("INSERT OR REPLACE INTO execution_lane_meta VALUES (?,?)", (key, encoded))

    def _request(self, endpoint, payload):
        return common.api_request(self.config["hub_url"].rstrip("/") + endpoint, self.config["token"], payload, timeout=3)

    def _freeze(self, db, record):
        output = common.safe_child(self.root, "runs/" + record["id"])
        identity = (record["id"], record.get("generation", 1), record["attempt"])
        last = db.execute("SELECT manifest,complete,source_stamp FROM execution_checkpoint_outbox "
                          "WHERE job_id=? AND generation=? AND attempt=? ORDER BY rowid DESC LIMIT 1",
                          identity).fetchone()
        if last and not last[1]:
            return
        if (last and record.get("state") == "running" and not record.get("stop_at")
                and common.now() - json.loads(last[0])["time"] < CHECKPOINT_INTERVAL_SECONDS):
            return
        manifest = common.read_json(output / "checkpoint.json")
        if not manifest:
            spec = record.get("spec", {})
            if ((record.get("resume_checkpoint") or {}).get("adapter")
                    and not (output / f"platform-restore-{record['attempt']}.json").is_file()):
                return  # Never advertise a partially unpacked or rejected restore.
            if (self.native_backups and record.get("state") in ("running", "paused", "interrupted", "failed")
                    and spec.get("project_bundle_id") and spec.get("resume_supported") is False):
                # Stop transitions bypass the normal cadence for a last snapshot.
                check = (*identity, record["state"], bool(record.get("stop_at")))
                if common.now() >= self.next_native_check.get(check, 0):
                    self.next_native_check[check] = common.now() + min(10, CHECKPOINT_INTERVAL_SECONDS)
                    self._freeze_native(db, record, output, identity, last)
            return
        source = common.safe_child(output, manifest["path"])
        manifest = checkpoint({**manifest, "size": source.stat().st_size})
        key = (record["id"], record.get("generation", 1), record["attempt"], manifest["sha256"])
        if db.execute("SELECT 1 FROM execution_checkpoint_outbox WHERE job_id=? AND generation=? AND attempt=? AND sha256=?", key).fetchone():
            return
        target = common.safe_child(self.root, "execution-cache/" + record["id"] + "/" + manifest["sha256"])
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            temporary = target.with_suffix(".copying")
            digest = hashlib.sha256()
            with source.open("rb") as reader, temporary.open("wb") as writer:
                for data in iter(lambda: reader.read(1024 * 1024), b""):
                    if self.stop.is_set():
                        break
                    writer.write(data)
                    digest.update(data)
            if self.stop.is_set() or temporary.stat().st_size != manifest["size"] or digest.hexdigest() != manifest["sha256"]:
                temporary.unlink()
                return  # The producer replaced a checkpoint while it was copied.
            os.replace(temporary, target)
        with db:
            db.execute("INSERT OR IGNORE INTO execution_checkpoint_outbox(job_id,generation,attempt,sha256,manifest,path) VALUES (?,?,?,?,?,?)",
                       (*key, json.dumps(manifest), str(target)))

    def _freeze_native(self, db, record, output, identity, last):
        timestamp = common.now()
        sources = _native_sources(output, record["attempt"])
        if not sources:
            return
        folder = common.safe_child(output, f"work-attempt-{record['attempt']}/run_output")
        stamp = json.dumps(sorted((p.relative_to(folder).as_posix(), info) for p, info in sources.items()))
        if last and last[2] == stamp:
            return
        newest = max((p for p in sources if p.name == "progress.json"), key=lambda p: sources[p][2])
        with open(newest, "rb", opener=_open_native) as reader:
            progress = json.loads(reader.read(1024 * 1024 + 1))
        step = progress.get("epoch") if isinstance(progress, dict) else None
        if type(step) is not int or not 0 <= step <= 2**53 - 1:
            return
        if sum(info[1] for info in sources.values()) >= MAX_CHECKPOINT:
            raise ValueError("Native checkpoint exceeds transfer limit")
        cache = common.safe_child(self.root, "execution-cache/" + record["id"])
        cache.mkdir(parents=True, exist_ok=True)
        temporary = common.safe_child(cache, "native.copying")
        try:
            with zipfile.ZipFile(temporary, "w") as archive:
                for path, expected in sources.items():
                    name = path.relative_to(folder).as_posix()
                    with open(path, "rb", opener=_open_native) as source, archive.open(name, "w", force_zip64=True) as dest:
                        info = os.fstat(source.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (
                                info.st_ino, info.st_size, info.st_mtime_ns) != expected:
                            return
                        remaining = info.st_size
                        while remaining:
                            block = source.read(min(remaining, 1024 * 1024))
                            if not block or self.stop.is_set():
                                return
                            dest.write(block)
                            remaining -= len(block)
            if sources != _native_sources(output, record["attempt"]):
                return
            digest = common.sha256_file(temporary, cancelled=self.stop.is_set)
            manifest = checkpoint({"path": "native-backup.zip", "backup_only": True,
                                   "size": temporary.stat().st_size, "sha256": digest,
                                   "step": step, "time": timestamp}, allow_backup=True)
            target = common.safe_child(cache, digest)
            os.replace(temporary, target)
            with db:
                db.execute("INSERT OR IGNORE INTO execution_checkpoint_outbox"
                           "(job_id,generation,attempt,sha256,manifest,path,source_stamp) VALUES(?,?,?,?,?,?,?)",
                           (*identity, digest, json.dumps(manifest), str(target), stamp))
        finally:
            temporary.unlink(missing_ok=True)

    def _upload(self, db, record):
        row = db.execute("SELECT * FROM execution_checkpoint_outbox WHERE job_id=? AND generation=? AND attempt=? AND complete=0 ORDER BY rowid LIMIT 1",
                         (record["id"], record.get("generation", 1), record["attempt"])).fetchone()
        if not row:
            return
        manifest = json.loads(row["manifest"])
        body = {"job_id": row["job_id"], "generation": row["generation"], "attempt": row["attempt"],
                "manifest": manifest, "offset": 0, "data": ""}
        # Query the durable receiver offset on every cycle; a lost ACK is safe.
        response = self._request("/api/execution/checkpoints", body)
        offset = response["offset"]
        if type(offset) is not int or not 0 <= offset <= manifest["size"]:
            raise ValueError("Invalid checkpoint receiver offset")
        if not response.get("complete") and not self.stop.is_set():
            path = common.safe_child(self.root, "execution-cache/" + record["id"] + "/" + manifest["sha256"])
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read(CHUNK)
            response = self._request("/api/execution/checkpoints", {**body, "offset": offset, "data": base64.b64encode(data).decode("ascii")})
            offset = response["offset"]
        if type(offset) is not int or not 0 <= offset <= manifest["size"] or (response.get("complete") and offset != manifest["size"]):
            raise ValueError("Invalid checkpoint upload acknowledgment")
        with db:
            db.execute("UPDATE execution_checkpoint_outbox SET offset=?,complete=? WHERE job_id=? AND generation=? AND attempt=? AND sha256=?",
                       (offset, int(bool(response.get("complete"))), row["job_id"], row["generation"], row["attempt"], row["sha256"]))
        if response.get("complete"):
            self._meta(db, "last_checkpoint_received_at", common.now())
            self._clean_cache(db, row["job_id"])
        return True

    def _clean_cache(self, db, job_id, finished=False):
        # Never use an arbitrary path from the database or an algorithm output.
        if finished:
            _clear_adapter(self.root, job_id)
        rows = db.execute("SELECT rowid,sha256,complete,generation,attempt FROM execution_checkpoint_outbox "
                          "WHERE job_id=? ORDER BY generation DESC,attempt DESC,rowid DESC", (job_id,)).fetchall()
        verified = max(((g, a) for _, _, complete, g, a in rows if complete), default=(0, 0))
        pending = {sha for _, sha, complete, g, a in rows if not complete and not finished and (g, a) >= verified}
        for rowid, digest, complete, generation, attempt in rows:
            if not complete and not finished and (generation, attempt) >= verified:
                continue
            if digest not in pending and re.fullmatch("[0-9a-f]{64}", digest):
                owned_path(self.root, f"execution-cache/{job_id}/{digest}").unlink(missing_ok=True)
            if finished or rowid != rows[0][0]:
                with db:
                    db.execute("DELETE FROM execution_checkpoint_outbox WHERE rowid=?", (rowid,))

    def _restore(self, db, record):
        manifest = record.get("resume_checkpoint")
        if not manifest or record.get("checkpoint_restored"):
            return
        adapted = manifest.get("adapter") == profile_checkpoint.CAPABILITY
        if adapted:
            meta = {k: v for k, v in manifest.items() if k not in
                    ("adapter", "contract", "epochs", "source_attempt", "source_gpu")}
            if not checkpoint(meta, allow_backup=True).get("backup_only") or not profile_checkpoint.eligible(record["spec"]):
                raise ValueError("Invalid profile recovery assignment")
            folder = adapter_folder(self.root, record)
            marker = owned_path(folder, "grant.json")
            target = owned_path(folder, "checkpoint.zip")
        else:
            manifest = checkpoint(manifest)
            output = common.safe_child(self.root, "runs/" + record["id"])
            output.mkdir(parents=True, exist_ok=True)
            marker = output / (".execution-resume-" + str(record["generation"]) + ".json")
            relative = "recovery/" + str(record["generation"]) + "/" + manifest["sha256"]
            target = common.safe_child(output, relative)
        if common.read_json(marker) == manifest:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(".partial")
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > manifest["size"]:
            partial.unlink()
            offset = 0
        response = self._request("/api/execution/checkpoints/download", {"job_id": record["id"], "generation": record["generation"], "offset": offset})
        if response.get("manifest") != manifest or response.get("offset") != offset:
            raise ValueError("Assigned checkpoint identity changed during restore")
        data = base64.b64decode(response["data"], validate=True)
        if len(data) > CHUNK or offset + len(data) > manifest["size"] or (not data and offset != manifest["size"]):
            raise ValueError("Invalid checkpoint download chunk")
        with partial.open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self._meta(db, "restoring", {"job_id": record["id"], "confirmed_bytes": offset + len(data), "size": manifest["size"]})
        if offset + len(data) == manifest["size"]:
            if common.sha256_file(partial) != manifest["sha256"]:
                partial.unlink()
                raise ValueError("Restored checkpoint checksum mismatch")
            os.replace(partial, target)
            if not adapted:
                common.atomic_json(output / "checkpoint.json", {key: item for key, item in {**manifest, "path": relative}.items() if key != "size"})
            common.atomic_json(marker, manifest)
            self._meta(db, "restoring", None)

    def _run(self):
        db = worker_database.connect(self.root / "node.sqlite3", timeout=5, write_lock=self.write_lock,
                                     storage_faults=self.storage_faults)
        db.row_factory = sqlite3.Row
        cleaned = set()
        try:
            while not self.stop.is_set():
                try:
                    enabled = db.execute("SELECT value FROM metadata WHERE key='execution_protocol'").fetchone()
                    if enabled and json.loads(enabled[0]) == 1:
                        records = scan_index.due(db, 'checkpoint')
                        scanned = []
                        errors = []
                        for record in records:
                            if self.stop.is_set():
                                break
                            try:
                                finished = (record.get("state") in ("succeeded", "canceled")
                                            or bool(record.get("execution_retired") and record.get("execution_finished")))
                                identity = (record["id"], record.get("generation"), finished)
                                if identity not in cleaned:
                                    self._clean_cache(db, record["id"], finished)
                                    cleaned.add(identity)
                                if finished or record.get("execution_retired"):
                                    # A new generation or a change of ownership wakes the task.
                                    scanned.append((record, 86400))
                                    continue
                                if (record.get("checkpoint_restored") and (record.get("resume_checkpoint") or {}).get("adapter")
                                        and identity + ("restored",) not in cleaned and record.get("state") == "running"
                                        and (self.root / "runs" / record["id"] / f"platform-restore-{record['attempt']}.json").is_file()):
                                    _clear_adapter(self.root, record["id"])
                                    cleaned.add(identity + ("restored",))
                                self._restore(db, record)
                                if record.get("resume_checkpoint") and not record.get("checkpoint_restored"):
                                    scanned.append((record, 0.25))
                                    continue
                                self._freeze(db, record)
                                sent = self._upload(db, record)
                                # Check again immediately after a chunk, including the last:
                                # a newer checkpoint may have arrived during the transfer.
                                quiet = not sent and record.get("state") in ("paused", "interrupted", "failed")
                                scanned.append((record, 60 if quiet else 0.25))
                            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                                # One broken publication must not starve other experiments.
                                errors.append(record["id"] + ": " + str(error))
                                scanned.append((record, 3))
                        scan_index.completed_batch(db, 'checkpoint', scanned)
                        self._meta(db, "last_error", "; ".join(errors)[:500] if errors else None)
                        self._meta(db, "next_retry_at", common.now() + 3 if errors else None)
                        if errors:
                            self.stop.wait(3)
                            continue
                    self.stop.wait(0.25)
                except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as error:
                    # Errors stay in the execution lane and never block state or final results.
                    db.rollback()
                    try:
                        message = str(error).replace(self.config['token'], '[redacted]')[:500]
                        self._meta(db, "last_error", message)
                        self._meta(db, "next_retry_at", common.now() + 3)
                    except sqlite3.Error as reporting_error:
                        if not (worker_database.transient(reporting_error) or worker_database.storage_full(reporting_error)):
                            raise
                        print("Checkpoint status deferred / 断点状态暂缓: " + message, flush=True)
                    self.stop.wait(3)
        finally:
            db.close()
