"""Explorer-readable latest copies. Immutable backup objects remain authoritative."""
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
import unicodedata
import uuid
from collections import deque, OrderedDict
from contextlib import contextmanager
from pathlib import PurePosixPath
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from .compat import is_path_within
from .storage import StorageError, digest


log = logging.getLogger(__name__)

BROWSE_JOBS_SQL = """ FROM browse_jobs j
    CROSS JOIN items i ON i.drive_id=j.drive_id AND i.item_id=j.item_id
    CROSS JOIN objects o ON i.object_id=o.object_id WHERE NOT EXISTS
    (SELECT 1 FROM purge_jobs p WHERE p.resource_id=o.object_id AND p.state='pending')"""


class HashingReader:
    def __init__(self, stream, checksum):
        self.stream = stream
        self.checksum = checksum

    def read(self, size=-1):
        block = self.stream.read(size)
        self.checksum.update(block)
        return block


def short_id(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def safe_name(name, identity, limit=100, max_bytes=255):
    """Preserve ordinary names/extensions; disambiguate lossy Windows conversions."""
    original = str(name)
    name = unicodedata.normalize("NFC", original)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .") or "unnamed"
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        name = "_" + name
    if name != original or (limit is not None and len(name) > limit) or len(name.encode("utf-8")) > max_bytes:
        suffix = PurePosixPath(name).suffix[:20]
        stem = name[:-len(suffix)] if suffix else name
        suffix = suffix.encode("utf-8")[:max_bytes - 15].decode("utf-8", errors="ignore")
        if limit is not None:
            stem = stem[:max(1, limit - len(suffix) - 14)]
        stem = stem.encode("utf-8")[:max_bytes - len(suffix.encode("utf-8")) - 14].decode("utf-8", errors="ignore")
        name = stem + "__" + short_id(identity) + suffix
    return name


class BrowsePublisher:
    def __init__(self, config, db, storage):
        self.config, self.db, self.storage = config, db, storage
        self._drive_users = {}
        self._profiles = {}
        self._item_payloads = OrderedDict()
        self._site_sources = {}
        self._directory_lock = threading.Lock()
        self._prepared_directories = set()
        self._metrics_lock = threading.Lock()
        self._metrics = dict.fromkeys(("prepare", "db", "copy", "fsync", "worker", "cleanup"), 0.0)
        self._metric_files = self._metric_bytes = 0
        self._metrics_started = time.monotonic()
        self._browse_root = None

    @contextmanager
    def _measure(self, name):
        started = time.perf_counter()
        try:
            yield
        finally:
            with self._metrics_lock:
                self._metrics[name] += time.perf_counter() - started

    def _one(self, sql, args=()):
        with self._measure("db"):
            return self.db.one(sql, args)

    def _all(self, sql, args=()):
        with self._measure("db"):
            return self.db.all(sql, args)

    def _copy_timed(self, entry, source):
        with self._measure("worker"):
            return self._copy_pending(entry, source)

    def _open_temporary(self, temporary, parent, relative):
        with self._directory_lock:
            if parent not in self._prepared_directories:
                parent.mkdir(parents=True, exist_ok=True)
                self._prepared_directories.add(parent)
        try:
            return temporary.open("xb")
        except FileNotFoundError:
            # A user may remove an empty browse directory during publication.
            # Retry creation once; other errors retain the normal retry path.
            with self._directory_lock:
                parent.mkdir(parents=True, exist_ok=True)
            self.path(relative)
            return temporary.open("xb")

    def path(self, relative):
        parts = PurePosixPath(relative).parts
        if not parts or parts[0] != "browse" or any(p in (".", "..") for p in parts):
            raise StorageError("invalid_browse_path")
        result = self.storage.path(relative)
        browse_root = self._browse_root or (self.storage.root / "browse").resolve()
        if not is_path_within(result, browse_root):
            raise StorageError("browse_path_outside_view")
        return result

    def destination(self, row):
        drive_id = row["drive_id"]
        if drive_id not in self._drive_users:
            drive = self._one("SELECT user_id FROM drives WHERE drive_id=?", (drive_id,))
            self._drive_users[drive_id] = drive["user_id"] if drive else drive_id
        user_id = self._drive_users[drive_id]
        if user_id not in self._profiles:
            account = self._one("SELECT profile FROM accounts WHERE user_id=?", (user_id,))
            self._profiles[user_id] = json.loads(account["profile"]) if account else {}
        profile = self._profiles[user_id]
        # Explorer folders use the human-readable Microsoft 365 display name.
        # The stable user ID suffix still prevents collisions between namesakes.
        label = profile.get("displayName") or user_id
        base = ["browse", safe_name(label, user_id, 45, self.config.browse_name_max_bytes - 14) + "__" + short_id(user_id),
                "drive_" + short_id(row["drive_id"]), "deleted" if row["deleted"] else "current"]
        if drive_id not in self._site_sources:
            self._site_sources[drive_id] = self._one("""SELECT s.site_id,s.profile AS site_profile,d.profile
                FROM site_drives d JOIN sites s ON s.site_id=d.site_id WHERE d.drive_id=?""", (drive_id,))
        source = self._site_sources[drive_id]
        if source:
            site = json.loads(source["site_profile"])
            library = json.loads(source["profile"])
            user_id = source["site_id"]
            base = ["browse", "SharePoint",
                    safe_name(site.get("displayName") or site.get("name") or user_id, user_id, 40, self.config.browse_name_max_bytes - 14) + "__" + short_id(user_id),
                    safe_name(library.get("name") or drive_id, drive_id, 40, self.config.browse_name_max_bytes - 14) + "__" + short_id(drive_id),
                    "deleted" if row["deleted"] else "current"]
        item = json.loads(row["source_payload"])
        folders, seen = [], {row["item_id"]}
        parent = item.get("parentReference", {}).get("id")
        while parent:
            if parent in seen:
                raise StorageError("browse_parent_cycle")
            seen.add(parent)
            key = (drive_id, parent)
            if key not in self._item_payloads:
                found = self._one("SELECT payload FROM items WHERE drive_id=? AND item_id=?", key)
                self._item_payloads[key] = json.loads(found["payload"]) if found else None
                if len(self._item_payloads) > 8192:
                    self._item_payloads.popitem(last=False)
            self._item_payloads.move_to_end(key)
            payload = self._item_payloads[key]
            if payload is None:
                folders.append("_unknown_" + short_id(parent))
                break
            info = payload
            if "root" in info:
                break
            folders.append(safe_name(info.get("name", parent), parent, 50, self.config.browse_name_max_bytes - 14) + "__" + short_id(parent))
            parent = info.get("parentReference", {}).get("id")
        name = safe_name(item.get("name") or json.loads(row["payload"]).get("name", row["item_id"]), row["item_id"], limit=None, max_bytes=self.config.browse_name_max_bytes)
        relative = "/".join(base + list(reversed(folders)) + [name])
        # Linux PATH_MAX includes the terminating NUL; default usable budget is
        # 4095 UTF-8 bytes. Reserve collision suffix headroom for allocation.
        if len(str(self.storage.root / relative).encode("utf-8")) > self.config.browse_path_max_bytes - 14:
            relative = "/".join(["browse", "_long_paths", short_id(user_id), short_id(row["drive_id"]),
                                 short_id(row["item_id"]), safe_name(name, row["item_id"], limit=None, max_bytes=self.config.browse_name_max_bytes)])
        if len(str(self.storage.root / relative).encode("utf-8")) > self.config.browse_path_max_bytes - 14:
            raise StorageError("browse_path_limit_exceeded")
        return relative

    def allocate(self, relative, row, reserved):
        identity = (row["drive_id"], row["item_id"])
        def occupied(candidate):
            owner = reserved.get(candidate.casefold())
            if owner is not None:
                return owner != identity
            entry = self._one("""SELECT drive_id,item_id FROM browse_files
                WHERE relative_path=? COLLATE NOCASE LIMIT 1""", (candidate,))
            return entry is not None and (entry["drive_id"], entry["item_id"]) != identity
        if occupied(relative):
            path = PurePosixPath(relative)
            original_suffix = path.suffix
            suffix = original_suffix[:20]
            stem = path.name[:-len(original_suffix)] if original_suffix else path.name
            stem = stem.encode("utf-8")[:self.config.browse_name_max_bytes - len(suffix.encode("utf-8")) - 14].decode("utf-8", errors="ignore")
            relative = str(path.with_name(stem + "__" + short_id("/".join(identity)) + suffix))
        if occupied(relative):
            raise StorageError("browse_name_collision")
        reserved[relative.casefold()] = identity
        return relative

    def resume(self, entry):
        pending = json.loads(entry["pending"])
        source = self._one("SELECT * FROM objects WHERE object_id=?", (pending["object_id"],))
        if not source:
            raise StorageError("browse_source_missing")
        target_stat = self._copy_pending(dict(entry), dict(source))
        self._commit_pending(entry, target_stat)

    def _copy_pending(self, entry, source):
        # Worker I/O only. No SQLite connection or mutable path allocator here.
        pending = json.loads(entry["pending"])
        target, temporary = self.path(pending["path"]), self.path(pending["temporary"])
        if target.exists():
            self.storage.check(check_space=False)
            actual = digest(target)
            if actual not in (pending["sha256"], pending.get("previous_hash")):
                raise StorageError("browse_file_modified_outside_backup")
        else:
            actual = None
        if actual != pending["sha256"]:
            with self.storage.reserve(source["size"]):
                original = self.storage.path(source["relative_path"])
                source_stat = original.stat()
                if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size != source["size"]:
                    raise StorageError("browse_source_checksum_mismatch")
                # This exact temp path was persisted before writing; retry can safely replace it.
                if temporary.exists():
                    self.storage.remove(pending["temporary"])
                copied_hash = hashlib.sha256()
                with original.open("rb") as src, self._open_temporary(temporary, target.parent, pending["temporary"]) as dst:
                    with self._measure("copy"):
                        shutil.copyfileobj(HashingReader(src, copied_hash), dst, self.config.download_chunk_bytes)
                    with self._measure("fsync"):
                        dst.flush()
                        os.fsync(dst.fileno())
                if copied_hash.hexdigest() != pending["sha256"]:
                    raise StorageError("browse_copy_checksum_mismatch")
                if temporary.stat().st_size != source["size"]:
                    raise StorageError("browse_copy_size_mismatch")
                self.storage.check(check_space=False)
                # Catch edits made while copying before replacing an owned destination.
                if target.exists() and digest(target) not in (pending["sha256"], pending.get("previous_hash")):
                    raise StorageError("browse_file_modified_outside_backup")
                os.replace(temporary, target)
        # Browse is a disposable view of verified immutable objects. Preserve
        # the streamed source hash and size checks, without a full target reread.
        target_stat = target.stat()
        if target_stat.st_size != source["size"]:
            raise StorageError("browse_size_mismatch")
        if actual == pending["sha256"] and temporary.exists():
            self.storage.remove(pending["temporary"])
        return target_stat

    def _commit_pending(self, entry, target_stat):
        with self.db.transaction() as conn:
            self._commit_pending_on(conn, entry, target_stat)

    def _commit_pending_on(self, conn, entry, target_stat):
        pending = json.loads(entry["pending"])
        if entry["relative_path"] and entry["relative_path"] != pending["path"]:
            conn.execute("INSERT OR REPLACE INTO browse_cleanup VALUES (?,?,?)",
                         (entry["relative_path"], entry["object_id"], entry["sha256"]))
        conn.execute("""UPDATE browse_files SET relative_path=?,object_id=?,sha256=?,pending=NULL,error=NULL,
                size=?,mtime_ns=?
                WHERE drive_id=? AND item_id=?""", (pending["path"], pending["object_id"], pending["sha256"],
                                                     target_stat.st_size, target_stat.st_mtime_ns,
                                                     entry["drive_id"], entry["item_id"]))

    def cleanup(self):
        failed = 0
        for row in self._all("SELECT * FROM browse_cleanup"):
            try:
                path = self.path(row["relative_path"])
                if path.exists():
                    if digest(path) != row["sha256"]:
                        raise StorageError("browse_old_copy_modified")
                    self.storage.remove(row["relative_path"])
                with self.db.transaction() as conn:
                    conn.execute("DELETE FROM browse_cleanup WHERE relative_path=?", (row["relative_path"],))
            except (OSError, StorageError):
                failed += 1
        return failed

    def sync(self):
        self._item_payloads.clear()
        self._drive_users.clear()
        self._profiles.clear()
        self._site_sources.clear()
        self._browse_root = (self.storage.root / "browse").resolve()
        self._metrics_started = time.monotonic()
        with self._metrics_lock:
            self._metrics = dict.fromkeys(self._metrics, 0.0)
            self._metric_files = self._metric_bytes = 0
        published, failed, processed, cursor = 0, 0, 0, 0
        policy = "utf8-v1:{}:{}".format(self.config.browse_name_max_bytes, self.config.browse_path_max_bytes)
        previous = self._one("SELECT value FROM settings WHERE key='browse_path_policy'")
        if not previous or previous["value"] != policy:
            # Re-publish legacy flattened paths once. Existing valid browse
            # entries are not walked/copied wholesale just for a policy change.
            with self.db.transaction() as conn:
                queued = conn.execute("""INSERT OR IGNORE INTO browse_jobs(drive_id,item_id)
                    SELECT drive_id,item_id FROM browse_files
                    WHERE relative_path GLOB 'browse/_long_paths/*'""").rowcount
                conn.execute("""INSERT INTO settings(key,value) VALUES ('browse_path_policy',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (policy,))
            log.info("NAS 경로 정책 적용 name_bytes=%s path_bytes=%s queued=%s",
                     self.config.browse_name_max_bytes, self.config.browse_path_max_bytes, queued)
        self._horizon = self._one("SELECT COALESCE(MAX(rowid),0) FROM browse_jobs")[0]
        log.info("탐색기 보기 전체 작업 집계 시작")
        total = self._one("SELECT COUNT(*)" + BROWSE_JOBS_SQL + " AND j.rowid<=?", (self._horizon,))[0]
        self._progress = {"total": total, "processed": 0, "published": 0, "failed": 0, "last": 0.0}
        log.info("탐색기 보기 동기화 시작 files=%s concurrency=%s", total, self.config.browse_concurrency)
        self._report_progress(force=True)
        while True:
            result = self._sync_batch(cursor)
            published += result["published"]
            failed += result["failed"]
            processed += result["processed"]
            self._progress.update(processed=processed, published=published, failed=failed)
            if not result["processed"]:
                break
            cursor = result["cursor"]
            # Release superseded readable copies between bounded batches so a
            # legacy-path migration does not accumulate another full dataset.
            # Retained failures are counted once in the final cleanup below.
            self._report_progress(force=True, stage="cleanup")
            with self._measure("cleanup"):
                self.cleanup()
            log.info("탐색기 게시 체크포인트 processed=%s published=%s failed=%s", processed, published, failed)
        self.storage.check(check_space=False)
        with self._measure("cleanup"):
            failed += self.cleanup()
        self._report_progress(force=True, stage="complete", cleanup_failed=failed - self._progress["failed"])
        return {"published": published, "failed": failed, "path": str(self.storage.root / "browse")}

    def _report_progress(self, processed=0, published=0, failed=0, active=0, batch_total=0,
                         force=False, stage="publish", cleanup_failed=0):
        progress = getattr(self, "_progress", None)
        if progress is None:
            return
        now = time.monotonic()
        if now - self._metrics_started >= 30 or stage == "complete":
            with self._metrics_lock:
                elapsed = max(now - self._metrics_started, 0.000001)
                log.info("탐색기 게시 성능 files_s=%.2f completed_MiB_s=%.3f prepare_s=%.2f db_s=%.2f copy_s=%.2f fsync_s=%.2f worker_s=%.2f cleanup_s=%.2f",
                         self._metric_files / elapsed, self._metric_bytes / elapsed / 1024 ** 2,
                         *(self._metrics[key] for key in ("prepare", "db", "copy", "fsync", "worker", "cleanup")))
                self._metrics = dict.fromkeys(self._metrics, 0.0)
                self._metric_files = self._metric_bytes = 0
                self._metrics_started = now
        if not force and now - progress["last"] < 1:
            return
        progress["last"] = now
        done = progress["processed"] + processed
        total = progress["total"]
        log.info("탐색기 보기 동기화 진행 files=%s/%s published=%s failed=%s percent=%.3f%% active=%s concurrency=%s stage=%s batch_files=%s/%s batch_percent=%.1f%% cleanup_failed=%s",
                 done, total, progress["published"] + published, progress["failed"] + failed,
                 done * 100.0 / total if total else 100.0, active, self.config.browse_concurrency,
                 stage, processed, batch_total, processed * 100.0 / batch_total if batch_total else 100.0, cleanup_failed)

    def _sync_batch(self, cursor):
        self.storage.check(check_space=False)
        failed, published = 0, 0
        rows = self._all("SELECT o.*,i.payload AS source_payload,i.deleted,j.rowid AS browse_job_id" +
                           BROWSE_JOBS_SQL + " AND j.rowid>? AND j.rowid<=? ORDER BY j.rowid LIMIT 256",
                           (cursor, self._horizon))
        if not rows:
            return {"published": 0, "failed": 0, "processed": 0, "cursor": cursor}
        reserved = {}
        for entry in self._all("SELECT * FROM browse_files WHERE pending IS NOT NULL"):
            identity = (entry["drive_id"], entry["item_id"])
            if entry["relative_path"]:
                reserved[entry["relative_path"].casefold()] = identity
            if entry["pending"]:
                reserved[json.loads(entry["pending"])["path"].casefold()] = identity
        # A stale copy is not available for another item until cleanup succeeds.
        for row in self._all("SELECT relative_path FROM browse_cleanup"):
            reserved.setdefault(row["relative_path"].casefold(), ("cleanup", "cleanup"))
        total_rows = len(rows)
        processed_rows = 0
        log.debug("탐색기 보기 배치 시작 files=%s", total_rows)
        self._prepared_directories.clear()
        destinations = {}
        for row in rows:
            try:
                with self._measure("prepare"):
                    relative = self.destination(row)
                    destinations[(row["drive_id"], row["item_id"])] = relative
                    parts = PurePosixPath(relative).parts
                    for index in range(1, len(parts)):
                        reserved["/".join(parts[:index]).casefold()] = ("directory", "directory")
            except (ValueError, StorageError) as exc:
                destinations[(row["drive_id"], row["item_id"])] = exc
        pending_writes, skipped = [], []

        def flush_prepared():
            if not pending_writes and not skipped:
                return
            # No destination I/O while a SQLite write transaction is open.
            with self._measure("db"), self.db.transaction() as conn:
                conn.executemany("""INSERT INTO browse_files(drive_id,item_id,pending) VALUES (?,?,?)
                    ON CONFLICT(drive_id,item_id) DO UPDATE SET pending=excluded.pending,error=NULL""", pending_writes)
                for identity, target_stat in skipped:
                    conn.execute("UPDATE browse_files SET error=NULL,size=?,mtime_ns=? WHERE drive_id=? AND item_id=?",
                                 (target_stat.st_size, target_stat.st_mtime_ns, *identity))
                    conn.execute("DELETE FROM browse_jobs WHERE drive_id=? AND item_id=?", identity)
            pending_writes.clear()
            skipped.clear()

        def prepare(row):
            identity = (row["drive_id"], row["item_id"])
            entry = self._one("SELECT * FROM browse_files WHERE drive_id=? AND item_id=?", identity)
            if entry and entry["pending"]:
                pending = json.loads(entry["pending"])
                source = self._one("SELECT * FROM objects WHERE object_id=?", (pending["object_id"],))
                if not source:
                    raise StorageError("browse_source_missing")
                return dict(entry), dict(source), True
            relative = destinations[identity]
            if isinstance(relative, Exception):
                raise relative
            relative = self.allocate(relative, row, reserved)
            target = self.path(relative)
            same_path = entry and entry["relative_path"] == relative
            unchanged = same_path and entry["object_id"] == row["object_id"] and target.is_file()
            if unchanged:
                target_stat = target.stat()
                signature_matches = (entry["size"] == target_stat.st_size
                                     and entry["mtime_ns"] == target_stat.st_mtime_ns)
                verified = signature_matches or digest(target) == row["sha256"]
            else:
                verified = False
            if verified:
                skipped.append((identity, target_stat))
                return None
            if target.exists() and not same_path:
                raise StorageError("browse_unmanaged_destination_exists")
            pending = {"path": relative, "object_id": row["object_id"], "sha256": row["sha256"],
                       "temporary": str(PurePosixPath(relative).with_name(".backup-" + uuid.uuid4().hex + ".partial")),
                       "previous_hash": entry["sha256"] if same_path else None}
            encoded = json.dumps(pending)
            pending_writes.append((*identity, encoded))
            entry = dict(entry) if entry else {"drive_id": identity[0], "item_id": identity[1],
                                               "relative_path": None, "object_id": None, "sha256": None}
            entry["pending"] = encoded
            return entry, dict(row), False

        def failure(row, exc):
            nonlocal failed
            failed += 1
            identity = (row["drive_id"], row["item_id"])
            with self.db.transaction() as conn:
                conn.execute("INSERT OR IGNORE INTO browse_files(drive_id,item_id) VALUES (?,?)", identity)
                conn.execute("UPDATE browse_files SET error=? WHERE drive_id=? AND item_id=?",
                             (str(exc) if isinstance(exc, StorageError) else type(exc).__name__, *identity))
            log.error("탐색기 보기 갱신 실패 drive=%s item=%s type=%s", *identity, type(exc).__name__)

        remaining, ready = deque(rows), deque()
        outstanding = {}
        concurrency = self.config.browse_concurrency
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            while remaining or ready or outstanding:
                # Start the first streams promptly, then prepare bounded groups
                # ahead of those streams. Persist all intents BEFORE submitting.
                if remaining and not ready:
                    count = concurrency if not outstanding else 32
                    for _ in range(min(count, len(remaining))):
                        row = remaining.popleft()
                        try:
                            with self._measure("prepare"):
                                entry = prepare(row)
                            if entry is None:
                                processed_rows += 1
                            else:
                                ready.append((row, *entry))
                        except (OSError, StorageError, ValueError) as exc:
                            failure(row, exc)
                            processed_rows += 1
                        self._report_progress(processed_rows, published, failed, len(outstanding), total_rows)
                        if outstanding and any(future.done() for future in outstanding):
                            # Don't spend a long NAS preparation group leaving
                            # completed stream slots idle just to fill the group.
                            break
                    flush_prepared()
                while ready and len(outstanding) < concurrency:
                    row, entry, source, resuming = ready.popleft()
                    future = executor.submit(self._copy_timed, entry, source)
                    outstanding[future] = (row, entry, resuming)
                successful, errors = [], []
                if outstanding:
                    done, _ = wait(outstanding, timeout=1, return_when=FIRST_COMPLETED)
                    for future in done:
                        row, entry, resuming = outstanding.pop(future)
                        try:
                            successful.append((row, entry, resuming, future.result()))
                        except (OSError, StorageError, ValueError) as exc:
                            errors.append((row, exc))
                if successful:
                    # Completion and queue removal are one atomic commit. A crash
                    # before this commit leaves durable pending intents to resume.
                    with self._measure("db"), self.db.transaction() as conn:
                        for row, entry, resuming, target_stat in successful:
                            self._commit_pending_on(conn, entry, target_stat)
                            if not resuming:
                                conn.execute("DELETE FROM browse_jobs WHERE drive_id=? AND item_id=?",
                                             (row["drive_id"], row["item_id"]))
                    for row, entry, resuming, target_stat in successful:
                        if resuming:
                            remaining.appendleft(row)
                        else:
                            published += 1
                            processed_rows += 1
                            with self._metrics_lock:
                                self._metric_files += 1
                                self._metric_bytes += row["size"]
                for row, exc in errors:
                    failure(row, exc)
                    processed_rows += 1
                self._report_progress(processed_rows, published, failed, len(outstanding), total_rows,
                                      force=processed_rows == total_rows)
        return {"published": published, "failed": failed, "processed": len(rows),
                "cursor": rows[-1]["browse_job_id"]}
