"""Retain immutable attachment copies while messages, drafts, or requests reference them.

Only app-issued UUIDs address stored files; client filenames never determine disk paths.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from time import monotonic, time
from uuid import UUID, uuid4

from models.attachment import is_upload_id
from services.attachment_errors import AttachmentError, AttachmentReferencesUnavailableError
from services.local_work import check_local_cancelled
from services.project_access import directory_identity, is_link
from services.storage_attachment_cleanup import attachment_blob_id, reviewed_copy_file

logger = logging.getLogger(__name__)


class AttachmentStore:
    """Manage durable originals and process-local read leases without open database handles."""

    SCHEMA_VERSION = "0.2"
    DRAFT_TTL = 24 * 60 * 60

    def __init__(
        self, root: Path, *, references: Callable[[], set[str]] | None = None,
        referenced: Callable[[str], bool] | None = None,
    ) -> None:
        """Defer filesystem work until uploads or existing records are accessed."""
        self.root = root
        self.references = references or set
        self.referenced = referenced or (lambda identity: identity in self.references())
        self.on_change: Callable[[set[str] | None], None] | None = None
        self._lock = RLock()
        self._ready = False
        self._busy: dict[str, int] = {}
        self._released: set[str] = set()
        self._reconciled = False
        self._retry_files: dict[str, tuple[float, int]] = {}

    def _initialize(self) -> None:
        """Validate the manifest before cleaning interrupted staging and orphaned blobs."""
        if self._ready:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        manifest = self.root / "manifest.sqlite3"
        if not manifest.exists() and any(self.root.glob("*.blob")):
            raise AttachmentError(
                "attachment_store_version", "The attachment manifest is missing. Existing originals were preserved; restore the storage backup.", "", 409,
            )
        with closing(sqlite3.connect(manifest)) as db:
            db.execute("BEGIN IMMEDIATE")
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            versions = (
                db.execute("SELECT schema_version FROM store_metadata").fetchall()
                if "store_metadata" in tables else []
            )
            if tables and (
                versions not in ([("0.1",)], [(self.SCHEMA_VERSION,)])
                or not {"uploads", "store_metadata"} <= tables
            ):
                raise AttachmentError(
                    "attachment_store_version", "Attachment storage requires a compatible application version.", "", 409,
                )
            db.execute(
                "CREATE TABLE IF NOT EXISTS uploads ("
                "id TEXT PRIMARY KEY, filename TEXT NOT NULL, size_bytes INTEGER NOT NULL, "
                "sha256 TEXT NOT NULL, created_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0, "
                "unclaimed_until REAL NOT NULL)"
            )
            if versions == [("0.1",)]:
                # Give existing unowned copies a full grace period during the first upgrade.
                db.execute("ALTER TABLE uploads ADD COLUMN unclaimed_until REAL NOT NULL DEFAULT 0")
                db.execute("UPDATE uploads SET unclaimed_until=?", (time() + self.DRAFT_TTL,))
                db.execute("UPDATE store_metadata SET schema_version=?", (self.SCHEMA_VERSION,))
            db.execute(
                "CREATE TABLE IF NOT EXISTS attachment_drafts ("
                "draft_id TEXT NOT NULL, attachment_id TEXT NOT NULL, expires_at REAL NOT NULL, "
                "PRIMARY KEY (draft_id, attachment_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS closed_attachment_drafts ("
                "draft_id TEXT PRIMARY KEY, expires_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS closed_drafts_expiry ON closed_attachment_drafts(expires_at)"
            )
            if not tables:
                db.execute("CREATE TABLE store_metadata (schema_version TEXT NOT NULL)")
                db.execute("INSERT INTO store_metadata VALUES (?)", (self.SCHEMA_VERSION,))
            db.execute(
                "CREATE INDEX IF NOT EXISTS uploads_expiry ON uploads(unclaimed_until) "
                "WHERE deleted=0 AND unclaimed_until>0"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS drafts_expiry ON attachment_drafts(expires_at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS drafts_attachment "
                "ON attachment_drafts(attachment_id, expires_at)"
            )
            retained = {row[0] for row in db.execute("SELECT id FROM uploads WHERE deleted=0")}
            db.commit()
        paths = list(self.root.iterdir())
        self._ready = True
        for path in paths:
            if path.suffix not in {".part", ".blob"}:
                continue
            try:
                identity = str(UUID(path.stem))
            except ValueError:
                continue
            if path.suffix == ".part" or identity not in retained:
                self._remove_file(path.name)
        if self._retry_files:
            self._changed()

    @staticmethod
    def validate_filename(filename: str) -> str:
        """Accept a display basename without permitting paths or control characters."""
        if (
            not filename.strip() or len(filename) > 255
            or filename in {".", ".."}
            or any(char in filename for char in '/\\:')
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        ):
            raise AttachmentError(
                "attachment_name_invalid", "Supply a filename without directories or control characters.", "",
            )
        return filename

    def stage(self, filename: str, max_bytes: int) -> "StagedUpload":
        """Allocate an owned writer before asynchronous work can be cancelled."""
        return StagedUpload(self, self.validate_filename(filename), max_bytes)

    def get(self, attachment_id: str) -> dict:
        """Resolve a live original or require explicit reselection after deletion or loss."""
        identity = str(UUID(attachment_id))
        with self._lock:
            self._initialize()
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                return self._get_live_original(db, identity)

    def _get_live_original(self, db: sqlite3.Connection, identity: str) -> dict:
        """Validate and read an original through the caller's manifest connection."""
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        row = cursor.execute("SELECT * FROM uploads WHERE id=?", (identity,)).fetchone()
        if row is None or row["deleted"] or not (self.root / f"{identity}.blob").is_file():
            raise AttachmentError(
                "attachment_source_missing", "This uploaded original is unavailable. Select the file again.", identity, 410,
            )
        return self._metadata(dict(row))

    @staticmethod
    def _metadata(row: dict) -> dict:
        """Expose an upload's identity and integrity information without its disk location."""
        return {
            "attachment_id": row["id"], "filename": row["filename"],
            "size_bytes": row["size_bytes"], "sha256": row["sha256"],
            "created_at": row["created_at"],
            "available": True,
            "reference": {"source": "upload", "attachment_id": row["id"]},
        }

    def list(self) -> list[dict]:
        """List copies still retained by ownership or the temporary selection grace period."""
        with self._lock:
            if not self.root.exists():
                return []
            self._initialize()
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT * FROM uploads WHERE deleted=0 ORDER BY created_at DESC").fetchall()
            return [
                {
                    **self._metadata(dict(row)),
                    "available": (self.root / f"{row['id']}.blob").is_file(),
                }
                for row in rows
            ]

    def describe_copies(self, attachment_ids: set[str]) -> dict[str, dict]:
        """Look up safe display metadata without reading file contents or changing the store."""
        identities = {identity for identity in attachment_ids if is_upload_id(identity)}
        unavailable = {
            identity: {"filename": None, "size_bytes": None, "available": False}
            for identity in identities
        }
        if not identities:
            return unavailable
        copies = {}
        try:
            with self._lock, self._existing_manifest(allow_legacy=True) as opened:
                if opened is None:
                    return unavailable
                db, root, directory, manifest = opened
                for batch in self._batches(identities):
                    check_local_cancelled()
                    placeholders = ",".join("?" for _ in batch)
                    rows = db.execute(
                        "SELECT id, filename, size_bytes, deleted FROM uploads "
                        f"WHERE id IN ({placeholders})", batch,
                    )
                    for row in rows:
                        check_local_cancelled()
                        identity = row["id"]
                        filename, size = row["filename"], row["size_bytes"]
                        if (not isinstance(filename, str) or not isinstance(size, int)
                                or size < 0 or row["deleted"] not in (0, 1)):
                            continue
                        try:
                            self.validate_filename(filename)
                        except AttachmentError:
                            continue
                        path = root / f"{identity}.blob"
                        try:
                            info = path.lstat() if not row["deleted"] else None
                        except OSError:
                            info = None
                        copies[identity] = {
                            "filename": filename,
                            "size_bytes": size,
                            "available": (
                                info is not None and not is_link(info) and stat.S_ISREG(info.st_mode)
                                and info.st_nlink == 1 and info.st_size == size
                            ),
                        }
                self._require_manifest_identity(root, directory, manifest)
        except (OSError, sqlite3.Error):
            return unavailable
        return unavailable | copies

    def validate_originals(self, attachment_ids: list[str]) -> None:
        """Verify retained originals before reusing an exact failed-request payload."""
        for identity in set(attachment_ids):
            check_local_cancelled()
            metadata = self.get(identity)
            path = self.root / f"{metadata['attachment_id']}.blob"
            digest = hashlib.sha256()
            size = 0
            with path.open("rb") as original:
                while chunk := original.read(65536):
                    check_local_cancelled()
                    size += len(chunk)
                    if size > metadata["size_bytes"]:
                        break
                    digest.update(chunk)
            if size != metadata["size_bytes"] or digest.hexdigest() != metadata["sha256"]:
                raise AttachmentError(
                    "attachment_source_damaged", "The uploaded original changed or is damaged. Select the file again.", identity, 410,
                )

    def claim(self, attachment_ids: list[str]) -> Callable[[], None]:
        """Prevent deletion until all owning requests finish worker and provider cleanup."""
        identities = {str(UUID(value)) for value in attachment_ids}
        with self._lock:
            for identity in identities:
                self._busy[identity] = self._busy.get(identity, 0) + 1
        released = False

        def release() -> None:
            """Release each original once, including after a cancelled request."""
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                idle = False
                for identity in identities:
                    self._busy[identity] -= 1
                    if not self._busy[identity]:
                        del self._busy[identity]
                        self._released.add(identity)
                        idle = True
                if idle:
                    self._changed()

        return release

    def delete(self, attachment_id: str) -> None:
        """Tombstone an idle original before removing bytes so stale references never revive."""
        identity = str(UUID(attachment_id))
        with self._lock:
            self._initialize()
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                if not db.execute("SELECT 1 FROM uploads WHERE id=?", (identity,)).fetchone():
                    raise AttachmentError("attachment_source_missing", "Uploaded attachment not found.", identity, 410)
                if self._is_protected(identity, db):
                    raise AttachmentError(
                        "attachment_in_use", "This attachment is used by a conversation, draft, or request. Remove those references before deleting it.", identity, 409,
                    )
                self._mark_deleted(db, identity)
                db.commit()
            self._remove_file(f"{identity}.blob")
            self._changed()

    def _is_protected(self, identity: str, db: sqlite3.Connection) -> bool:
        """Check one copy's committed, active-reader, and live-draft owners."""
        return bool(
            self._busy.get(identity) or self.referenced(identity)
            or db.execute(
                "SELECT 1 FROM attachment_drafts WHERE attachment_id=? AND expires_at>? LIMIT 1",
                (identity, time()),
            ).fetchone()
        )

    @staticmethod
    def _mark_deleted(db: sqlite3.Connection, identity: str) -> None:
        """Persist removal intent before dropping the managed bytes."""
        db.execute("UPDATE uploads SET deleted=1 WHERE id=?", (identity,))

    @contextmanager
    def _existing_manifest(self, *, writable: bool = False, allow_legacy: bool = False):
        """Open only an existing safe manifest without initializing or sweeping the store."""
        root = self.root.absolute()
        manifest = root / "manifest.sqlite3"
        try:
            directory = directory_identity(root)
        except FileNotFoundError:
            yield None
            return
        try:
            info = manifest.lstat()
        except FileNotFoundError:
            if any(attachment_blob_id(path.name) is not None for path in root.iterdir()):
                raise OSError("The attachment manifest is missing.")
            yield None
            return
        if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("The attachment manifest is not an ordinary file.")
        with manifest.open("rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise OSError("The attachment manifest changed.")
            header = source.read(20)
        # A read-only WAL connection may create coordination files. Managed copies use rollback journals.
        if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
            raise OSError("The attachment manifest requires a compatible local database.")
        mode = "rw" if writable else "ro"
        with closing(sqlite3.connect(manifest.as_uri() + f"?mode={mode}", uri=True)) as db:
            versions = db.execute("SELECT schema_version FROM store_metadata").fetchall()
            if versions != [(self.SCHEMA_VERSION,)] and not (allow_legacy and versions == [("0.1",)]):
                raise OSError("The attachment manifest requires initialization by this app version.")
            db.row_factory = sqlite3.Row
            self._require_manifest_identity(root, directory, info)
            yield db, root, directory, info

    @staticmethod
    def _require_manifest_identity(root: Path, directory: tuple, manifest_info: os.stat_result) -> None:
        """Verify the same ordinary directory and manifest still own the reviewed copies."""
        current = (root / "manifest.sqlite3").lstat()
        if (directory_identity(root) != directory or not os.path.samestat(manifest_info, current)
                or is_link(current) or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1):
            raise OSError("Attachment storage changed while it was being accessed.")

    def _cleanup_item(
        self, db: sqlite3.Connection, path: Path, owner: tuple, row: sqlite3.Row,
    ) -> dict:
        """Determine whether a manifest-owned file can be selected for removal."""
        metadata = {"attachment_id": row["id"], "filename": row["filename"],
                    "created_at": row["created_at"], "pending_removal": bool(row["deleted"])}
        record = (row["filename"], row["created_at"], row["sha256"], row["deleted"])
        if (not all(isinstance(value, str) for value in record[:3]) or row["deleted"] not in (0, 1)
                or not isinstance(row["unclaimed_until"], (int, float))):
            return {"attachment_id": row["id"], "state": "unavailable", "reason": "metadata_unavailable"}
        try:
            file = reviewed_copy_file(path, (*owner, *record))
        except FileNotFoundError:
            return {**metadata, "state": "unavailable", "reason": "copy_missing"}
        except OSError:
            return {**metadata, "state": "unavailable", "reason": "copy_unavailable"}
        metadata["size_bytes"] = file["size_bytes"]
        try:
            if self._is_protected(row["id"], db):
                return {**metadata, "state": "protected", "reason": "in_use"}
        except AttachmentReferencesUnavailableError:
            return {**metadata, "state": "unavailable", "reason": "references_unavailable"}
        return {**metadata, "state": "available", "revision": file["revision"]}

    def review_cleanup(self, offset: int, limit: int) -> dict:
        """List only physically present, registered copies without writing the manifest."""
        with self._lock, self._existing_manifest() as opened:
            if opened is None:
                return {"items": [], "total": 0, "next_offset": None}
            db, root, directory, manifest = opened
            owner = (directory, manifest.st_dev, manifest.st_ino)
            identities = set()
            for path in root.iterdir():
                check_local_cancelled()
                if (identity := attachment_blob_id(path.name)) is not None:
                    identities.add(identity)
            rows = []
            for batch in self._batches(identities):
                check_local_cancelled()
                placeholders = ",".join("?" for _ in batch)
                rows.extend(db.execute(f"SELECT * FROM uploads WHERE id IN ({placeholders})", batch))
            rows.sort(key=lambda row: (str(row["created_at"]), row["id"]))
            items = [self._cleanup_item(db, root / f"{row['id']}.blob", owner, row)
                     for row in rows[offset:offset + limit]]
            self._require_manifest_identity(root, directory, manifest)
        next_offset = offset + len(items)
        return {"items": items, "total": len(rows), "next_offset": next_offset if next_offset < len(rows) else None}

    def remove_reviewed_copies(self, selections: list[tuple[str, str]]) -> dict:
        """Recheck ownership and file revisions under the same lock used by automatic cleanup."""
        with self._lock, self._existing_manifest(writable=True) as opened:
            if opened is None:
                return {"items": [{"attachment_id": identity, "outcome": "missing"} for identity, _ in selections]}
            db, root, directory, manifest = opened
            owner = (directory, manifest.st_dev, manifest.st_ino)
            items = []
            for value, revision in selections:
                check_local_cancelled()
                identity = str(UUID(value))
                item = {"attachment_id": identity}
                items.append(item)
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        self._require_manifest_identity(root, directory, manifest)
                        row = db.execute("SELECT * FROM uploads WHERE id=?", (identity,)).fetchone()
                        if row is None:
                            item.update(outcome="missing")
                            continue
                        filename = f"{identity}.blob"
                        current = self._cleanup_item(db, root / filename, owner, row)
                        if current.get("reason") == "copy_missing":
                            item.update(outcome="missing")
                            continue
                        if current["state"] != "available":
                            item.update(outcome=current["state"], reason=current["reason"])
                            continue
                        if current["revision"] != revision:
                            item.update(outcome="changed")
                            continue
                        self._require_manifest_identity(root, directory, manifest)
                        self._mark_deleted(db, identity)
                except (OSError, sqlite3.Error):
                    logger.warning("Could not confirm removal of a managed attachment copy.", exc_info=True)
                    item.update(outcome="failed")
                    continue
                removed = self._remove_file(filename)
                self._changed()
                item.update(outcome="removed" if removed else "pending_removal")
        return {"items": items}

    def replace_draft(
        self, draft_id: str, attachment_ids: list[str],
        released_attachment_ids: list[str] | None = None, close: bool = False,
    ) -> None:
        """Update a draft and prevent late renewals after a tab closes it."""
        draft_id = str(UUID(draft_id))
        identities = {str(UUID(value)) for value in attachment_ids}
        if close and identities:
            raise ValueError("A closing attachment draft must have an empty selection.")
        released = {str(UUID(value)) for value in released_attachment_ids or []} - identities
        with self._lock:
            self._initialize()
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                # Serialize the close check and selection update in the manifest.
                db.execute("BEGIN IMMEDIATE")
                now = time()
                if close:
                    db.execute(
                        "INSERT INTO closed_attachment_drafts VALUES (?, ?) "
                        "ON CONFLICT(draft_id) DO UPDATE SET expires_at=excluded.expires_at",
                        (draft_id, now + self.DRAFT_TTL),
                    )
                elif db.execute(
                    "SELECT 1 FROM closed_attachment_drafts WHERE draft_id=? AND expires_at>?",
                    (draft_id, now),
                ).fetchone():
                    raise AttachmentError(
                        "attachment_draft_closed", "This attachment draft has closed.", "", 409,
                    )
                previous = {row[0] for row in db.execute(
                    "SELECT attachment_id FROM attachment_drafts WHERE draft_id=?", (draft_id,),
                )}
                removed = (previous - identities) | released
                for identity in identities - previous:
                    self._get_live_original(db, identity)
                if identities == previous:
                    db.execute(
                        "UPDATE attachment_drafts SET expires_at=? WHERE draft_id=?",
                        (now + self.DRAFT_TTL, draft_id),
                    )
                else:
                    db.execute("DELETE FROM attachment_drafts WHERE draft_id=?", (draft_id,))
                    db.executemany(
                        "INSERT INTO attachment_drafts VALUES (?,?,?)",
                        [(draft_id, identity, now + self.DRAFT_TTL) for identity in identities],
                    )
                    db.executemany(
                        "UPDATE uploads SET unclaimed_until=0 WHERE id=?",
                        [(identity,) for identity in identities - previous],
                    )
                self._make_eligible(db, removed)
                db.commit()
            self._released.update(removed)
            self._changed(removed)

    @staticmethod
    def _batches(identities: set[str]) -> Iterator[tuple[str, ...]]:
        """Bound SQL parameters while querying only the affected upload identities."""
        ordered = sorted(identities)
        for start in range(0, len(ordered), 500):
            yield tuple(ordered[start:start + 500])

    def _make_eligible(self, db: sqlite3.Connection, identities: set[str]) -> None:
        """Persist the end of the grace period for released or expired copies."""
        for batch in self._batches(identities):
            placeholders = ",".join("?" for _ in batch)
            db.execute(
                "UPDATE uploads SET unclaimed_until=0 WHERE deleted=0 "
                f"AND unclaimed_until>0 AND id IN ({placeholders})", batch,
            )

    def collect(self, candidates: set[str] | None = None) -> list[str]:
        """Check expired, released, and explicitly eligible copies for unused originals.

        Args:
            candidates: Copy IDs whose provisional grace may end before its deadline.
        """
        with self._lock:
            if not self.root.exists():
                self._released.clear()
                self._reconciled = True
                return []
            self._initialize()
            now = time()
            eligible = {str(UUID(identity)) for identity in (candidates or ())}
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                eligible.update(row[0] for row in db.execute(
                    "SELECT attachment_id FROM attachment_drafts WHERE expires_at<=?", (now,),
                ))
                eligible.update(row[0] for row in db.execute(
                    "SELECT id FROM uploads WHERE deleted=0 "
                    "AND unclaimed_until>0 AND unclaimed_until<=?", (now,),
                ))
                # A request lease ending can unblock deletion without ending upload grace.
                pending = eligible | self._released
                if not self._reconciled:
                    pending.update(row[0] for row in db.execute(
                        "SELECT id FROM uploads WHERE deleted=0 AND unclaimed_until=0",
                    ))
                db.execute("DELETE FROM attachment_drafts WHERE expires_at<=?", (now,))
                db.execute("DELETE FROM closed_attachment_drafts WHERE expires_at<=?", (now,))
                self._make_eligible(db, eligible)
                db.commit()
                # Retain rechecks if ownership verification defers deletion.
                self._released.update(pending)
                identities = set()
                for batch in self._batches(pending):
                    placeholders = ",".join("?" for _ in batch)
                    rows = db.execute(
                        "SELECT id FROM uploads WHERE deleted=0 AND unclaimed_until=0 "
                        f"AND id IN ({placeholders}) AND NOT EXISTS ("
                        "SELECT 1 FROM attachment_drafts "
                        "WHERE attachment_id=uploads.id AND expires_at>?)",
                        (*batch, now),
                    ).fetchall()
                    identities.update(
                        identity for (identity,) in rows
                        if not self._busy.get(identity) and not self.referenced(identity)
                    )
                for batch in self._batches(identities):
                    placeholders = ",".join("?" for _ in batch)
                    db.execute(
                        f"UPDATE uploads SET deleted=1 WHERE id IN ({placeholders})", batch,
                    )
                db.commit()
            self._released.clear()
            self._reconciled = True
            retry = {name for name, (due, _) in self._retry_files.items() if due <= monotonic()}
            for name in retry | {f"{identity}.blob" for identity in identities}:
                self._remove_file(name)
            return list(identities)

    def next_cleanup_delay(self) -> float | None:
        """Combine persisted wall-clock expiries and monotonic retries as a wait duration."""
        with self._lock:
            if self._released:
                return 0
            if not self.root.exists():
                return None
            self._initialize()
            with closing(sqlite3.connect(self.root / "manifest.sqlite3")) as db:
                deadlines = [
                    db.execute(
                        "SELECT MIN(unclaimed_until) FROM uploads "
                        "WHERE deleted=0 AND unclaimed_until>0"
                    ).fetchone()[0],
                    db.execute("SELECT MIN(expires_at) FROM attachment_drafts").fetchone()[0],
                    db.execute("SELECT MIN(expires_at) FROM closed_attachment_drafts").fetchone()[0],
                ]
            delays = [max(0, due - time()) for due in deadlines if due is not None]
            delays.extend(max(0, due - monotonic()) for due, _ in self._retry_files.values())
            return min(delays, default=None)

    def _remove_file(self, name: str) -> bool:
        """Retry only failed owned paths with exponential delay capped at five minutes."""
        try:
            (self.root / name).unlink(missing_ok=True)
        except OSError:
            attempts = self._retry_files.get(name, (0, 0))[1] + 1
            self._retry_files[name] = (monotonic() + min(2 ** min(attempts - 1, 9), 300), attempts)
            logger.warning("Could not remove an unused attachment copy; a targeted retry was scheduled.", exc_info=True)
            return False
        else:
            self._retry_files.pop(name, None)
            return True

    def _changed(self, identities: set[str] | None = None) -> None:
        """Wake the cleanup scheduler after a deadline or owning request changes."""
        if self.on_change is not None:
            self.on_change(identities)


class StagedUpload:
    """Own an unpublished upload and remove partial bytes on every unsuccessful exit."""

    def __init__(self, store: AttachmentStore, filename: str, max_bytes: int) -> None:
        """Allocate an opaque identity without creating files on the event loop."""
        self.store, self.filename, self.max_bytes = store, filename, max_bytes
        self.id = str(uuid4())
        self.path = store.root / f"{self.id}.part"
        self.size = 0
        self.digest = hashlib.sha256()
        self._file = None
        self.published = False

    def open(self) -> None:
        """Initialize storage and exclusively create this upload's staging file."""
        with self.store._lock:
            self.store._initialize()
            self._file = self.path.open("xb")

    def write(self, data: bytes) -> None:
        """Enforce actual byte limits independently of the supplied Content-Length."""
        check_local_cancelled()
        if self.size + len(data) > self.max_bytes:
            raise AttachmentError(
                "attachment_too_large", f"Upload exceeds the local read limit of {self.max_bytes} bytes.", self.filename, 413,
            )
        self._file.write(data)
        self.digest.update(data)
        self.size += len(data)

    def seal(self) -> None:
        """Flush the complete original before validation and atomic publication."""
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        self._file = None

    def publish(self) -> dict:
        """Publish the validated original only after the manifest transaction succeeds."""
        check_local_cancelled()
        with self.store._lock:
            created_at = datetime.now(timezone.utc).isoformat()
            self.path.replace(self.store.root / f"{self.id}.blob")
            with closing(sqlite3.connect(self.store.root / "manifest.sqlite3")) as db:
                db.execute(
                    "INSERT INTO uploads (id,filename,size_bytes,sha256,created_at,unclaimed_until) VALUES (?,?,?,?,?,?)",
                    (self.id, self.filename, self.size, self.digest.hexdigest(), created_at, time() + self.store.DRAFT_TTL),
                )
                db.commit()
            self.published = True
            self.store._changed()
            return self.store.get(self.id)

    def abort(self, *, discard: bool = False) -> None:
        """Close partial writes and remove originals that were never published."""
        if self._file is not None:
            self._file.close()
            self._file = None
        with self.store._lock:
            self.store._remove_file(self.path.name)
            if self.published and discard:
                self.store.delete(self.id)
            if not self.published:
                self.store._remove_file(f"{self.id}.blob")
            if self.store._retry_files:
                self.store._changed()
