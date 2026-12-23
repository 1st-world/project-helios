"""Validate pinned connections and bounded Workspace inputs before explicit work resumption.

Automatic scope uses metadata, while explicitly selected files also use content hashes.
These checks do not store credentials or lock the filesystem against subsequent changes.
"""

import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path

from models.app_settings import MEMORY_POLICY_FIELDS
from services.context_budget import ContextChangedError
from services.local_work import check_local_cancelled
from services.project_access import (
    WORKSPACE_IGNORE_FILE, ProjectAccess, ProjectReadError, directory_identity, final_handle_path, is_link, signature,
)
from services.workspace_service import WorkspaceAccessError

WORKSPACE_MANIFEST_LIMIT = 100_000
CONNECTION_FINGERPRINT_VERSION = 2
_EXCLUDED_PATH_REASONS = {"hidden_path", "ignored_path", "protected_path"}
_DIRECTORY_ARCHIVE = getattr(stat, "FILE_ATTRIBUTE_ARCHIVE", 0x20)
_MEMORY_PLANNING_FIELDS = {
    "configured_trigger_tokens", "trigger_adjusted", "effective_keep_recent_tokens",
    "summary_target_tokens", "compaction_target_tokens",
    "use_saved_summaries", "generation_enabled", "background_enabled",
}


@dataclass(frozen=True)
class WorkspaceCheckpoint:
    """Keep Workspace authority separate from visible entries and optional write evidence."""

    manifest: str
    authority: str
    other_entries: str | None = None
    write_entries: tuple[tuple[str, tuple | None], ...] = ()
    overview_sha256: str | None = None
    legacy_manifest: str | None = field(default=None, compare=False, repr=False)
    other_root_entries: str | None = None

    def matches_manifest(self, saved: str | None) -> bool:
        """Recognize the current manifest or a positively verified prior representation."""
        return saved == self.manifest or (self.legacy_manifest is not None and saved == self.legacy_manifest)

    def entry_stamps(self) -> dict[str, str | None]:
        """Retain an opaque metadata stamp or a verified vacancy for each affected name."""
        return {path: _digest(entry) if entry is not None else None for path, entry in self.write_entries}


def _digest(value: object) -> str:
    """Hash a deterministic JSON value without retaining its encoded payload."""
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def connection_fingerprint(
    profile, memory_policy=None, *, context: object = None,
    version: int = CONNECTION_FINGERPRINT_VERSION, legacy_name: str | None = None,
) -> str:
    """Hash request settings, accepting older checkpoints with their recorded display name."""
    try:
        if (
            type(version) is not int
            or version not in {1, CONNECTION_FINGERPRINT_VERSION}
        ):
            raise ValueError("Unsupported connection fingerprint version.")
        profile_data = asdict(profile) if is_dataclass(profile) else profile
        if isinstance(profile_data, dict):
            if version == CONNECTION_FINGERPRINT_VERSION:
                profile_data = {
                    key: value for key, value in profile_data.items()
                    if key != "name"
                }
            elif legacy_name is not None:
                profile_data = {**profile_data, "name": legacy_name}
        policy_data = getattr(memory_policy, "policy", memory_policy)
        if isinstance(policy_data, dict):
            # Live guards check revocation separately; planning metadata does not alter prepared checkpoint input.
            policy_data = {
                key: value for key, value in policy_data.items()
                if key != "revision" and key not in _MEMORY_PLANNING_FIELDS
            }
        if isinstance(context, dict) and isinstance(context.get("settings"), dict):
            # Generation switches do not change prepared input; memory-use revocation has live guards.
            context = {**context, "settings": {
                key: value for key, value in context["settings"].items()
                if key not in MEMORY_POLICY_FIELDS
            }}
        return _digest({
            "profile": profile_data, "memory_policy": policy_data,
            "context": context,
        })
    except (TypeError, ValueError, OverflowError):
        raise ContextChangedError(
            "The saved connection policy could not be verified. Prepare a new request."
        ) from None


def _entry_signature(info: os.stat_result) -> tuple:
    """Include entry type, hardlink count, and Windows visibility in metadata identity."""
    return (
        *signature(info), info.st_mode, info.st_nlink,
        getattr(info, "st_file_attributes", 0),
    )


def _directory_identity(info: os.stat_result) -> tuple:
    """Ignore directory timestamps and the archive marker affected by child changes."""
    return (
        info.st_dev, info.st_ino, info.st_mode,
        getattr(info, "st_file_attributes", 0) & ~_DIRECTORY_ARCHIVE,
    )


def workspace_fingerprint(
    workspace, protected: list[Path], *, max_entries: int = WORKSPACE_MANIFEST_LIMIT,
) -> str:
    """Read the original whole-manifest fingerprint for a legacy checkpoint."""
    return workspace_checkpoint(workspace, protected, max_entries=max_entries).manifest


def _nonfile_write_entry(access: ProjectAccess, records: dict, name: str) -> tuple | None:
    """Classify an observed write path when it is no longer a verified regular file."""
    try:
        vacant = access.resolve_vacant(name)
        if vacant.relative_to(access.root).as_posix() == name:
            return None
        return ("case_variant", vacant.relative_to(access.root).as_posix())
    except (FileNotFoundError, NotADirectoryError):
        return ("missing_parent",)
    except ProjectReadError as exc:
        if exc.code == "directory_required":
            return ("missing_parent",)
        if exc.code == "project_target_exists":
            directory = records.get(("directory", name))
            if directory is not None:
                return ("directory", directory)
            link = records.get(("link", name))
            if link is not None:
                return ("link", link)
            folded = name.casefold()
            for (kind, other), value in sorted(records.items()):
                if other.casefold() == folded:
                    return ("case_variant", kind, other, value)
            return ("occupied", exc.code)
        if exc.code in {"linked_path", "hidden_path", "ignored_path"}:
            link = records.get(("link", name))
            return ("link", link) if link is not None else ("unavailable", exc.code)
        raise


def workspace_checkpoint(
    workspace, protected: list[Path], *, max_entries: int = WORKSPACE_MANIFEST_LIMIT,
    write_paths: tuple[str, ...] = (), previous_manifest: str | None = None,
    allow_nonfile_write_paths: bool = False,
) -> WorkspaceCheckpoint:
    """Hash an authorized metadata manifest or fail closed on changes and resource limits.

    Access checks read only bounded ignore-policy files; source file contents are not read.
    Hidden, ignored, and protected trees are excluded, and links are never traversed.
    When write paths are provided, record their present or vacant entries separately.
    Compare a prior directory-attribute representation only when a saved digest differs.
    """
    if type(max_entries) is not int or max_entries < 1:
        raise ValueError("Workspace manifest limit must be a positive integer.")
    try:
        if workspace.root is None:
            raise ProjectReadError("workspace_required")
        binding = (
            str(workspace.root), workspace.revision, workspace.session_id, workspace.read_options,
        )
        access = ProjectAccess(Path(workspace.root), protected, options=workspace.read_options)
        if access.root != workspace.root:
            raise ProjectReadError("workspace_changed")
        root_identity = directory_identity(access.root)
        policy_before = access.policy_stamp()
        rules = {name: digest for name, (_, digest) in policy_before[2] if digest is not None}
        policy_path = access.root / WORKSPACE_IGNORE_FILE
        try:
            policy_info = _entry_signature(policy_path.lstat())
        except FileNotFoundError:
            policy_info = None
        records = {("policy", WORKSPACE_IGNORE_FILE): policy_info}
        archived_directories = {}
        checked = [(policy_path, policy_info, True)]
        pending = [access.root]
        visited = 0
        while pending:
            check_local_cancelled()
            folder = pending.pop()
            relative_folder = folder.relative_to(access.root).as_posix()
            access.resolve(relative_folder)
            folder_info = folder.lstat()
            directory_before = _entry_signature(folder_info)
            identity = _directory_identity(folder_info)
            records[("directory", relative_folder)] = identity
            attributes = getattr(folder_info, "st_file_attributes", 0)
            if previous_manifest is not None and attributes & _DIRECTORY_ARCHIVE:
                archived_directories[relative_folder] = (*identity[:-1], attributes)
            checked.append((folder, directory_before, False))
            children = []
            with os.scandir(folder) as entries:
                for entry in entries:
                    check_local_cancelled()
                    visited += 1
                    if visited > max_entries:
                        raise ProjectReadError("workspace_manifest_limit")
                    path = folder / entry.name
                    relative = path.relative_to(access.root).as_posix()
                    try:
                        access.resolve(relative)
                    except ProjectReadError as exc:
                        if exc.code in _EXCLUDED_PATH_REASONS:
                            continue
                        if exc.code != "linked_path":
                            raise
                        access.resolve(relative_folder)
                        info = path.lstat()
                        if not is_link(info) and not (
                            stat.S_ISREG(info.st_mode) and info.st_nlink > 1
                        ):
                            # Parent replacement cannot become a link placeholder.
                            raise ProjectReadError("workspace_changed")
                        current = _entry_signature(info)
                        records[("link", relative)] = current
                        checked.append((path, current, False))
                        continue
                    info = path.lstat()
                    if is_link(info):
                        raise ProjectReadError("workspace_changed")
                    current = _entry_signature(info)
                    if stat.S_ISDIR(info.st_mode):
                        children.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        records[("file", relative)] = current
                        checked.append((path, current, False))
                    else:
                        raise ProjectReadError("unsupported_project_entry")
            if (
                _entry_signature(folder.lstat()) != directory_before
                or access.policy_stamp() != policy_before
            ):
                raise ProjectReadError("workspace_changed")
            pending.extend(sorted(children, reverse=True))

        for path, previous, policy in checked:
            check_local_cancelled()
            if not policy:
                parent_name = (
                    path.parent.relative_to(access.root).as_posix()
                    if path != access.root else "."
                )
                access.resolve(parent_name)
            try:
                current = _entry_signature(path.lstat())
            except FileNotFoundError:
                current = None
            if current != previous:
                raise ProjectReadError("workspace_changed")
        if (any(not isinstance(name, str) or name == "." or access.normalize(name) != name for name in write_paths)
                or len({name.casefold() for name in write_paths}) != len(write_paths)):
            raise ProjectReadError("invalid_project_path")
        write_entries = []
        for name in write_paths:
            entry = records.get(("file", name))
            if entry is None:
                if allow_nonfile_write_paths:
                    entry = _nonfile_write_entry(access, records, name)
                else:
                    # An excluded, linked, or newly occupied name is not verified vacancy.
                    vacant = access.resolve_vacant(name)
                    if vacant.relative_to(access.root).as_posix() != name:
                        raise ProjectReadError("workspace_changed")
            write_entries.append((name, entry))
        access.check_root()
        if (binding != (str(workspace.root), workspace.revision, workspace.session_id, workspace.read_options)
                or directory_identity(access.root) != root_identity or access.policy_stamp() != policy_before):
            raise ProjectReadError("workspace_changed")
        # Preserve hashes for saved checkpoints that already had the retired option off.
        read_options = {"ignore_hidden": binding[3].ignore_hidden, "use_gitignore": False}
        manifest_data = {
            "version": 2, "workspace": binding[:3],
            "read_options": read_options,
            "entries": [[*key, value] for key, value in sorted(records.items())],
        }
        manifest = _digest(manifest_data)
        legacy_manifest = None
        if previous_manifest is not None and previous_manifest != manifest and archived_directories:
            legacy_entries = [[kind, name, archived_directories.get(name, value) if kind == "directory" else value]
                              for kind, name, value in manifest_data["entries"]]
            if _digest({**manifest_data, "entries": legacy_entries}) == previous_manifest:
                legacy_manifest = previous_manifest
        authority = _digest({
            "workspace": binding[:3], "root_identity": root_identity,
            "read_options": read_options,
            "protected": sorted({str(path) for path in access.protected}),
            "rules": rules,
        })
        if not write_paths:
            return WorkspaceCheckpoint(manifest, authority, legacy_manifest=legacy_manifest)
        targets = {("file", name) for name in write_paths}
        manifest_data["entries"] = [entry for entry in manifest_data["entries"] if tuple(entry[:2]) not in targets]
        # A root-level write must not absorb a concurrent change to the rest of the listing.
        root_entries = [entry[:2] for entry in manifest_data["entries"] if "/" not in entry[1]]
        return WorkspaceCheckpoint(manifest, authority, _digest(manifest_data), tuple(write_entries),
                                   legacy_manifest=legacy_manifest, other_root_entries=_digest(root_entries))
    except (OSError, ProjectReadError, TypeError, ValueError):
        raise ContextChangedError(
            "The Workspace could not be verified for resumption. Prepare a new request."
        ) from None


def selected_files_fingerprint(
    workspace, paths: list[str], *, protected: list[Path] | None = None,
    max_total_bytes: int = 50_000_000,
) -> str:
    """Hash explicitly selected files, including consented hidden and ignored paths.

    Selection follows the existing Workspace boundary policy rather than automatic tool scope.
    Protected host paths, links, hardlinks, and handle identities are checked around bounded reads.
    """
    if type(max_total_bytes) is not int or max_total_bytes < 1:
        raise ValueError("Selected file content limit must be a positive integer.")
    try:
        if (workspace.root is None or not isinstance(paths, list)
                or len(paths) > WORKSPACE_MANIFEST_LIMIT
                or any(not isinstance(path, str) for path in paths)):
            raise WorkspaceAccessError("Selected file inputs are unavailable.")
        root = Path(workspace.root)
        access = ProjectAccess(root, protected or [], options=workspace.read_options)
        if access.root != root or is_link(root.lstat()):
            raise WorkspaceAccessError("Workspace identity changed.")
        root_identity = _directory_identity(root.lstat())
        binding = (str(root), workspace.revision, workspace.session_id)
        records = []
        checked = []
        selected = {}
        for name in paths:
            check_local_cancelled()
            resolved = access.resolve(name, policy=True)
            selected.setdefault(resolved, name)
        consumed = 0
        for path, name in sorted(selected.items()):
            check_local_cancelled()
            info = path.lstat()
            if (is_link(info) or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size > max_total_bytes - consumed):
                raise WorkspaceAccessError("Selected file content limit was exceeded.")
            before = _entry_signature(info)
            digest = hashlib.sha256()
            with access.open_file(path, policy=True) as source:
                opened = final_handle_path(source.fileno(), path)
                if (not opened.is_relative_to(root) or opened != path
                        or _entry_signature(os.fstat(source.fileno())) != before):
                    raise WorkspaceAccessError("Selected file identity changed.")
                while True:
                    check_local_cancelled()
                    chunk = source.read(min(64 * 1024, max_total_bytes - consumed + 1))
                    if not chunk:
                        break
                    consumed += len(chunk)
                    if consumed > max_total_bytes:
                        raise WorkspaceAccessError("Selected file content limit was exceeded.")
                    digest.update(chunk)
                if (_entry_signature(os.fstat(source.fileno())) != before
                        or final_handle_path(source.fileno(), path) != opened):
                    raise WorkspaceAccessError("Selected file changed while being read.")
            if (access.resolve(name, policy=True) != path
                    or _entry_signature(path.lstat()) != before):
                raise WorkspaceAccessError("Selected file changed while being read.")
            records.append((
                path.relative_to(root).as_posix(), before, digest.hexdigest(),
            ))
            checked.append((path, name, before))
        for path, name, before in checked:
            check_local_cancelled()
            if (access.resolve(name, policy=True) != path
                    or _entry_signature(path.lstat()) != before):
                raise WorkspaceAccessError("Selected file changed during verification.")
        if (binding != (str(workspace.root), workspace.revision, workspace.session_id)
                or _directory_identity(root.lstat()) != root_identity):
            raise WorkspaceAccessError("Workspace identity changed.")
        access.check_root()
        return _digest({"version": 1, "workspace": binding, "files": records})
    except (
        OSError, ProjectReadError, WorkspaceAccessError, TypeError, ValueError,
        RuntimeError,
    ):
        raise ContextChangedError(
            "Selected Workspace files could not be verified for resumption. Prepare a new request."
        ) from None
