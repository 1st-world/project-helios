"""Capture and verify the exact bytes of one authorized Workspace text file.

The snapshot is local. Its model-facing projection contains only a bounded excerpt
and an opaque revision reference.
"""

import codecs
import json
import os
import re
import stat
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import chain, islice
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from models.workspace import WorkspaceReadOptions
from services.bounded_io import read_bounded
from services.local_work import check_local_cancelled
from services.project_access import (
    PROJECT_WRITE_ARTIFACT_ID, PROJECT_WRITE_ARTIFACT_PREFIX,
    ProjectAccess, ProjectReadError, directory_identity, final_handle_path, is_link, project_file_version, signature,
)
from services.workspace_service import WorkspaceService


MAX_TARGET_BYTES = 1024 * 1024
MAX_TARGET_EXCERPT_BYTES = 16 * 1024
MAX_TARGET_EXCERPT_LINES = 200
_TEXT_LINE = re.compile(rb"[^\r\n]*(?:\r\n|[\r\n]|$)")
_CHANGED_WORKSPACE = {"workspace_changed", "workspace_required"}
_CHANGED_ACCESS = {"hidden_path", "ignored_path", "protected_path", "ignore_policy_unavailable"}
_CHANGED_FILE = {"file_changed", "binary_file", "unsupported_text_encoding", "project_target_too_large"}


class ProjectTargetConflict(ProjectReadError):
    """Report a stale target or changed authority without exposing file or host data."""

    def __init__(self, reason: str) -> None:
        """Keep the conflict code and the specific reason separate."""
        super().__init__("project_target_changed", reason=reason)


def _target_failure_reason(error: OSError | ProjectReadError) -> str:
    """Classify filesystem and policy errors consistently when a target cannot be verified."""
    if isinstance(error, OSError):
        if isinstance(error, (FileNotFoundError, NotADirectoryError)):
            return "path_changed"
        if isinstance(error, PermissionError) or getattr(error, "winerror", None) in {32, 33}:
            return "access_changed"
        return "target_unavailable"
    if error.code in _CHANGED_WORKSPACE:
        return "workspace_changed"
    if error.code in _CHANGED_ACCESS:
        return "access_changed"
    if error.code in _CHANGED_FILE:
        return "file_changed"
    if error.code in {"project_target_unavailable", "file_identity_unavailable"}:
        return error.reason or "target_unavailable"
    return "path_changed"


def file_identity(info: os.stat_result) -> tuple:
    """Identify the file and metadata that a future writer must preserve."""
    return (info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None),
            info.st_mode, info.st_nlink, getattr(info, "st_file_attributes", 0))


def selected_workspace_identity(workspace: WorkspaceService, protected: list[Path]) -> tuple:
    """Require the selected physical root before disclosing historical Workspace entries."""
    root = workspace.root
    if root is None:
        raise ProjectTargetConflict("workspace_changed")
    try:
        access = ProjectAccess(root, protected, options=workspace.read_options)
        if str(access.root) != str(root):
            raise ProjectTargetConflict("workspace_changed")
        identity = directory_identity(root)
        access.check_root()
        return identity
    except OSError:
        raise ProjectTargetConflict("workspace_changed") from None


def _line_endings(data: bytes) -> str:
    """Classify physical line endings without normalizing the source bytes."""
    crlf = data.count(b"\r\n")
    kinds = [kind for kind, present in (
        ("crlf", crlf > 0), ("lf", data.count(b"\n") > crlf), ("cr", data.count(b"\r") > crlf),
    ) if present]
    if len(kinds) > 1:
        return "mixed"
    return kinds[0] if kinds else "none"


@dataclass(frozen=True)
class ProjectTargetRevision:
    """Bind the exact content digest to the Workspace, parent chain, and file identity."""

    path: str
    content_sha256: str
    workspace: tuple = field(repr=False)
    parents: tuple = field(repr=False)
    file_identity: tuple = field(repr=False)
    policy: tuple = field(repr=False)

    def matches_saved_scope(self, root: Path | str | None, options: WorkspaceReadOptions) -> bool:
        """Match root and exclusions without reusing authority from a retired Git policy."""
        return (root is not None and self.workspace[0] == str(root)
                and self.workspace[3:5] == (options.ignore_hidden, False))

    @property
    def reference(self) -> str:
        """Derive a stable opaque reference that conveys no read or write authority."""
        return sha256(json.dumps((
            "project-target-v1", self.path, self.content_sha256, self.workspace,
            self.parents, self.file_identity, self.policy,
        ), ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProjectVacantRevision:
    """Bind a vacant file name to an authorized Workspace and its existing parent chain."""

    path: str
    workspace: tuple = field(repr=False)
    parents: tuple = field(repr=False)
    policy: tuple = field(repr=False)

    def matches_saved_scope(self, root: Path | str | None, options: WorkspaceReadOptions) -> bool:
        """Match the persistent Workspace root and exclusion options after restart."""
        return (root is not None and self.workspace[0] == str(root)
                and self.workspace[3:5] == (options.ignore_hidden, False))

    @property
    def reference(self) -> str:
        """Distinguish an absent entry from any existing file revision."""
        return sha256(json.dumps((
            "project-vacant-v1", self.path, self.workspace, self.parents, self.policy,
        ), ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProjectRecoveryEntry:
    """Record the current authorized directory entry for a decision that never writes files."""

    path: str
    workspace: tuple = field(repr=False)
    parents: tuple = field(repr=False)
    policy: tuple = field(repr=False)
    kind: str
    stamp: tuple | None = field(default=None, repr=False)
    content_sha256: str | None = field(default=None, repr=False)

    def public_result(self) -> dict:
        """Describe the observed entry and whether its bytes were verified."""
        return {"path": self.path, "kind": self.kind,
                "size_bytes": self.stamp[1][2] if self.kind == "file" else None,
                "content_verified": self.content_sha256 is not None}


def same_persistent_project_entry(
    current: ProjectTargetRevision | ProjectVacantRevision, recorded: ProjectTargetRevision | ProjectVacantRevision,
) -> bool:
    """Match the exact entry, root identity and policy across Workspace sessions."""
    return (current.path == recorded.path and current.workspace[0] == recorded.workspace[0]
            and current.workspace[3:] == recorded.workspace[3:] and current.parents == recorded.parents
            and current.policy == recorded.policy)


@dataclass(frozen=True)
class ProjectTargetSnapshot:
    """Keep verified UTF-8 bytes and encoding details for local proposal work."""

    revision: ProjectTargetRevision
    data: bytes = field(repr=False)
    has_bom: bool
    line_endings: str
    file_version: str
    encoding: str = "utf-8"

    def excerpt(self, start_line: int = 1, line_count: int = MAX_TARGET_EXCERPT_LINES) -> dict:
        """Project whole UTF-8 lines with original byte positions and continuation coverage."""
        if (type(start_line) is not int or start_line < 1
                or type(line_count) is not int or not 1 <= line_count <= MAX_TARGET_EXCERPT_LINES):
            raise ProjectReadError("invalid_line_range")
        if start_line > len(self.data) + 1:
            raise ProjectReadError("project_target_line_unavailable")
        check_local_cancelled()
        bom_size = len(codecs.BOM_UTF8) if self.has_bom else 0
        lines = (item for item in _TEXT_LINE.finditer(self.data, bom_size) if item.start() < item.end())
        selection = islice(lines, start_line - 1, start_line - 1 + line_count)
        first = next(selection, None)
        start = end = bom_size
        count = 0
        if first is None:
            if start_line != 1:
                raise ProjectReadError("project_target_line_unavailable")
        else:
            start = first.start()
            for item in chain((first,), selection):
                if item.end() - start > MAX_TARGET_EXCERPT_BYTES:
                    if not count:
                        raise ProjectReadError("project_target_excerpt_too_large")
                    break
                end = item.end()
                count += 1
        return {
            "path": self.revision.path, "base_ref": self.revision.reference,
            "start_line": start_line, "line_count": count, "byte_start": start, "byte_end": end,
            "text": self.data[start:end].decode("utf-8"),
            "next_line": start_line + count if end < len(self.data) else None,
        }


class ProjectTargetReader:
    """Use the automatic read policy for a single host-authorized relative file name."""

    def __init__(self, workspace: WorkspaceService, approved_path: str, protected: list[Path]) -> None:
        """Pin the selected Workspace and reject ambiguous path spellings."""
        self.workspace = workspace
        self.protected = list(protected)
        self.binding = self._binding()
        root = workspace.root
        if root is None:
            raise ProjectReadError("workspace_required")
        access = ProjectAccess(root, self.protected, options=workspace.read_options)
        try:
            normalized = access.normalize(approved_path)
        except UnicodeError:
            raise ProjectReadError("invalid_project_path") from None
        if normalized == "." or normalized != approved_path:
            raise ProjectReadError("invalid_project_path")
        if str(access.root) != str(root):
            raise ProjectTargetConflict("workspace_changed")
        self.approved_path = approved_path
        self.root = root
        try:
            self.root_identity = directory_identity(root)
        except OSError:
            raise ProjectTargetConflict("workspace_changed") from None

    def _binding(self) -> tuple:
        """Capture only the active binding fields relevant to authorization."""
        workspace = self.workspace
        # Keep the retired Git option slot to preserve saved evidence and opaque references.
        return (str(workspace.root), workspace.session_id, workspace.revision,
                workspace.read_options.ignore_hidden, False)

    def _access(self) -> ProjectAccess:
        """Reopen policy and confirm the root and ancestor identities on the same binding."""
        if self._binding() != self.binding:
            raise ProjectTargetConflict("workspace_changed")
        try:
            if directory_identity(self.root) != self.root_identity:
                raise ProjectTargetConflict("workspace_changed")
            access = ProjectAccess(self.root, self.protected, options=self.workspace.read_options)
        except ProjectTargetConflict:
            raise
        except OSError:
            raise ProjectTargetConflict("workspace_changed") from None
        except ProjectReadError as exc:
            raise ProjectTargetConflict(_target_failure_reason(exc)) from None
        if str(access.root) != str(self.root) or self._binding() != self.binding:
            raise ProjectTargetConflict("workspace_changed")
        return access

    def _check_open_file(
        self, path: Path, source: BinaryIO, original: os.stat_result, parents: tuple, *, access: ProjectAccess | None,
    ) -> None:
        """Require the open handle to still name the authorized regular file and parent chain."""
        if ((access is not None and str(access.resolve(self.approved_path)) != str(path))
                or directory_identity(path.parent) != parents
                or str(final_handle_path(source.fileno(), path)) != str(path)):
            raise ProjectTargetConflict("path_changed")
        opened = os.fstat(source.fileno())
        current = path.lstat()
        if (is_link(current) or not stat.S_ISREG(current.st_mode)
                or file_identity(opened) != file_identity(original)
                or file_identity(current) != file_identity(original)
                or signature(opened) != signature(original) or signature(current) != signature(original)):
            raise ProjectTargetConflict("file_changed")

    def check_recovery_parent(self, expected: ProjectTargetRevision | ProjectVacantRevision) -> Path:
        """Verify parent spelling, identity, and access even when the target name is vacant."""
        if self.approved_path != expected.path:
            raise ProjectTargetConflict("path_changed")
        if self.root_identity != expected.workspace[-1]:
            raise ProjectTargetConflict("workspace_changed")
        relative_parent = PurePosixPath(expected.path).parent.as_posix()
        access = self._access()
        try:
            parent = access.resolve(relative_parent)
            if (str(parent) != str(self.root / relative_parent) or directory_identity(parent) != expected.parents):
                raise ProjectTargetConflict("path_changed")
            if access.policy_stamp() != expected.policy:
                raise ProjectTargetConflict("access_changed")
        except ProjectTargetConflict:
            raise
        except (OSError, ProjectReadError) as exc:
            raise ProjectTargetConflict(_target_failure_reason(exc)) from None
        return parent

    def capture_absence(self) -> ProjectVacantRevision:
        """Capture a vacant leaf with two policy, spelling, and parent identity checks."""
        access = self._access()
        try:
            policy = access.policy_stamp()
            path = access.resolve_vacant(self.approved_path)
            parents = directory_identity(path.parent)
            current = self._access()
            if (str(current.resolve_vacant(self.approved_path)) != str(path)
                    or directory_identity(path.parent) != parents):
                raise ProjectTargetConflict("path_changed")
            if self._binding() != self.binding:
                raise ProjectTargetConflict("workspace_changed")
            if current.policy_stamp() != policy:
                raise ProjectTargetConflict("access_changed")
        except OSError as exc:
            raise ProjectReadError("project_target_unavailable", reason=_target_failure_reason(exc)) from None
        return ProjectVacantRevision(path.relative_to(self.root).as_posix(), (*self.binding, self.root_identity),
                                     parents, policy)

    def verify_absence(self, expected: ProjectVacantRevision) -> None:
        """Require the same authorized vacant entry before a later conditional operation."""
        if expected.workspace != (*self.binding, self.root_identity):
            raise ProjectTargetConflict("workspace_changed")
        if self.root / self.approved_path != self.root / expected.path:
            raise ProjectTargetConflict("path_changed")
        try:
            current = self.capture_absence()
        except ProjectTargetConflict:
            raise
        except ProjectReadError as exc:
            reason = "target_exists" if exc.code == "project_target_exists" else _target_failure_reason(exc)
            raise ProjectTargetConflict(reason) from None
        if current.path != expected.path or current.parents != expected.parents:
            raise ProjectTargetConflict("path_changed")
        if current.policy != expected.policy:
            raise ProjectTargetConflict("access_changed")

    def recovery_entry(self, expected: ProjectTargetRevision | ProjectVacantRevision) -> ProjectRecoveryEntry:
        """Review a vacant name, ordinary file, or directory without traversing or changing it."""
        parent = self.check_recovery_parent(expected)
        access = self._access()
        try:
            path = access.resolve(self.approved_path)
        except FileNotFoundError:
            vacant = self.capture_absence()
            if not same_persistent_project_entry(vacant, expected):
                raise ProjectTargetConflict("path_changed")
            return ProjectRecoveryEntry(vacant.path, vacant.workspace, vacant.parents, vacant.policy, "vacant")
        if str(path.parent) != str(parent) or path.name.casefold() != PurePosixPath(expected.path).name.casefold():
            raise ProjectTargetConflict("path_changed")
        info = path.lstat()
        if is_link(info) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ProjectTargetConflict("path_changed")
        kind = "file" if stat.S_ISREG(info.st_mode) else "directory"
        stamp = (file_identity(info), signature(info))
        digest = None
        if kind == "file" and info.st_size <= MAX_TARGET_BYTES:
            with access.open_file(path) as source:
                content = read_bounded(source, MAX_TARGET_BYTES)
                self._check_open_file(path, source, info, expected.parents, access=self._access())
                if len(content) != info.st_size:
                    raise ProjectTargetConflict("file_changed")
                digest = sha256(content).hexdigest()
        self.check_recovery_parent(expected)
        if str(self._access().resolve(self.approved_path)) != str(path):
            raise ProjectTargetConflict("path_changed")
        current = path.lstat()
        if (file_identity(current), signature(current)) != stamp:
            raise ProjectTargetConflict("file_changed")
        return ProjectRecoveryEntry(path.relative_to(self.root).as_posix(), (*self.binding, self.root_identity),
                                    expected.parents, expected.policy, kind, stamp, digest)

    def inspect_parked_original(self, expected: ProjectTargetRevision, artifact_id: str) -> tuple[bool, bool]:
        """Verify the private original and report observed absence of the approved target."""
        if not PROJECT_WRITE_ARTIFACT_ID.fullmatch(artifact_id):
            raise ProjectTargetConflict("path_changed")
        parent = self.check_recovery_parent(expected)
        parked = parent / f"{PROJECT_WRITE_ARTIFACT_PREFIX}{artifact_id}.original"
        try:
            original = parked.lstat()
        except FileNotFoundError:
            verified = False
        else:
            if (is_link(original) or file_identity(original) != expected.file_identity
                    or original.st_size > MAX_TARGET_BYTES):
                raise ProjectTargetConflict("file_changed")
            flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            # The journal can inspect this exact leaf after verifying the approved parent and original identity.
            with open(parked, "rb", opener=lambda path, _: os.open(path, flags)) as source:
                self._check_open_file(parked, source, original, expected.parents, access=None)
                data = read_bounded(source, MAX_TARGET_BYTES)
                self._check_open_file(parked, source, original, expected.parents, access=None)
            if len(data) != original.st_size or sha256(data).hexdigest() != expected.content_sha256:
                raise ProjectTargetConflict("file_changed")
            verified = True

        try:
            (parent / PurePosixPath(expected.path).name).lstat()
        except FileNotFoundError:
            target_absent = True
        else:
            target_absent = False
        self.check_recovery_parent(expected)
        return verified, target_absent

    def read(self) -> ProjectTargetSnapshot:
        """Read a bounded byte snapshot under the current pinned Workspace authority."""
        access = self._access()
        try:
            path = access.resolve(self.approved_path)
            parents = directory_identity(path.parent)
            original = path.lstat()
        except OSError as exc:
            raise ProjectReadError("project_target_unavailable", reason=_target_failure_reason(exc)) from None
        except ProjectReadError as exc:
            if exc.code in _CHANGED_WORKSPACE:
                raise ProjectTargetConflict(_target_failure_reason(exc)) from None
            raise
        if not stat.S_ISREG(original.st_mode) or is_link(original) or original.st_nlink != 1:
            raise ProjectReadError("project_target_not_file")
        try:
            policy = access.policy_stamp()
            with access.open_file(path) as source:
                self._check_open_file(path, source, original, parents, access=access)
                if original.st_size > MAX_TARGET_BYTES:
                    raise ProjectReadError("project_target_too_large")
                content = read_bounded(source, MAX_TARGET_BYTES)
                current_access = self._access()
                if current_access.policy_stamp() != policy:
                    raise ProjectTargetConflict("access_changed")
                self._check_open_file(path, source, original, parents, access=current_access)
                if self._binding() != self.binding:
                    raise ProjectTargetConflict("workspace_changed")
                if len(content) != original.st_size:
                    raise ProjectTargetConflict("file_changed")
        except (FileNotFoundError, NotADirectoryError):
            raise ProjectTargetConflict("path_changed") from None
        except OSError as exc:
            raise ProjectReadError("project_target_unavailable", reason=_target_failure_reason(exc)) from None
        except ProjectReadError as exc:
            if isinstance(exc, ProjectTargetConflict) or exc.code == "project_target_too_large":
                raise
            reason = _target_failure_reason(exc)
            if exc.code == "file_identity_unavailable":
                raise ProjectReadError("project_target_unavailable", reason=reason) from None
            raise ProjectTargetConflict(reason) from None
        if b"\0" in content:
            raise ProjectReadError("binary_file")
        try:
            content.decode("utf-8-sig")
        except UnicodeError:
            raise ProjectReadError("unsupported_text_encoding") from None
        revision = ProjectTargetRevision(
            path.relative_to(self.root).as_posix(), sha256(content).hexdigest(),
            (*self.binding, self.root_identity), parents, file_identity(original), policy,
        )
        return ProjectTargetSnapshot(revision, content, content.startswith(codecs.BOM_UTF8), _line_endings(content),
                                     project_file_version(signature(original)))

    def verify(self, expected: ProjectTargetRevision) -> ProjectTargetSnapshot:
        """Reopen the target and require the recorded identity, policy, and exact bytes."""
        if expected.workspace != (*self.binding, self.root_identity):
            raise ProjectTargetConflict("workspace_changed")
        # Match the approved path under filesystem rules before checking the captured spelling below.
        if self.root / self.approved_path != self.root / expected.path:
            raise ProjectTargetConflict("path_changed")
        try:
            current = self.read()
        except ProjectReadError as exc:
            if isinstance(exc, ProjectTargetConflict):
                raise
            raise ProjectTargetConflict(_target_failure_reason(exc)) from None
        actual = current.revision
        if actual.path != expected.path or actual.parents != expected.parents:
            raise ProjectTargetConflict("path_changed")
        if actual.policy != expected.policy:
            raise ProjectTargetConflict("access_changed")
        if actual != expected:
            raise ProjectTargetConflict("file_changed")
        return current
