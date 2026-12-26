"""Stage, rename, and remove verified Workspace files by handle on local NTFS."""

import ctypes
import os
import stat
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from hashlib import sha256
from pathlib import Path
from struct import Struct

from services.bounded_io import read_bounded
from services.local_work import check_local_cancelled
from services.project_access import (
    PROJECT_WRITE_ARTIFACT_ID, PROJECT_WRITE_ARTIFACT_PREFIX, WORKSPACE_IGNORE_FILE,
    ProjectReadError, final_handle_path, is_link, signature,
)
from services.project_checkpoint import MAX_SECURITY_DESCRIPTOR_BYTES, CheckpointEntry
from services.project_proposal import MAX_EDIT_BYTES, ProjectProposalError, require_change_target
from services.project_target import (
    MAX_TARGET_BYTES, ProjectTargetConflict, ProjectTargetReader, ProjectTargetRevision, ProjectVacantRevision,
    file_identity, same_persistent_project_entry,
)


_READ = 0x80000000
_WRITE = 0x40000000
_DELETE = 0x00010000
_SYNCHRONIZE = 0x00100000
_SHARE_READ = 1
_SHARE_WRITE = 2
_OPEN_EXISTING = 3
_OPEN_REPARSE_POINT = 0x00200000
_BACKUP_SEMANTICS = 0x02000000
_INVALID_HANDLE = ctypes.c_void_p(-1).value
SUPPORTED_FILE_ATTRIBUTES = 0x20 | 0x80 | 0x2000  # Archive, normal, and not content indexed.
_MAX_EA_BYTES = 64 * 1024
_EA_HEADER = Struct("<IBBH")  # FILE_FULL_EA_INFORMATION through EaValueLength.
_KERNEL_EA_PREFIX = b"$KERNEL."


class ProjectWriteMetadataUnverified(ProjectProposalError):
    """Retain the recovery lock when metadata cannot be verified after placement."""

    code = "replacement_metadata_unverified"

    def __init__(self, code: str = "replacement_metadata_unverified") -> None:
        """Expose the same recovery reason for publication and restart checks."""
        super().__init__(code)


class _UnicodeString(ctypes.Structure):
    """Describe a counted UTF-16 leaf name for a native relative open."""

    _fields_ = [("length", wintypes.USHORT), ("capacity", wintypes.USHORT), ("buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    """Anchor one native file operation to an open directory handle."""

    _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE),
                ("name", ctypes.POINTER(_UnicodeString)), ("attributes", wintypes.ULONG),
                ("security", ctypes.c_void_p), ("quality_of_service", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    """Receive the status and byte information returned by a native operation."""

    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class _RenameInfo(ctypes.Structure):
    """Lay out a native same-directory rename with replacement disabled."""

    _fields_ = [("flags", wintypes.ULONG), ("root", wintypes.HANDLE),
                ("name_length", wintypes.ULONG), ("name", wintypes.WCHAR * 1)]


class _FileId(ctypes.Structure):
    """Read the volume serial number and NTFS file ID from a directory handle."""

    _fields_ = [("volume", ctypes.c_uint64), ("identifier", ctypes.c_ubyte * 16)]


class _AttributeTag(ctypes.Structure):
    """Read attributes and the reparse tag from an opened entry."""

    _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]


class _BasicInfo(ctypes.Structure):
    """Update Windows file attributes while leaving all timestamps unspecified."""

    _fields_ = [(name, ctypes.c_int64) for name in ("creation", "access", "write", "change")] + [
        ("attributes", wintypes.DWORD),
    ]


class _StreamInfo(ctypes.Structure):
    """Identify the unnamed NTFS data stream and detect additional streams."""

    _fields_ = [("next", wintypes.DWORD), ("length", wintypes.DWORD), ("size", ctypes.c_int64),
                ("allocation", ctypes.c_int64), ("name", wintypes.WCHAR * 1)]


def _bind(library, name, result, *arguments):
    """Use the declared Windows ABI rather than ctypes' integer defaults."""
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def _leaf_bytes(name):
    """Keep native relative opens and renames confined to one directory entry."""
    if not name or name in {".", ".."} or any(char in name for char in "\\/:\0"):
        raise ProjectTargetConflict("path_changed")
    return name.encode("utf-16-le")


def _require_kernel_eas(data: bytes) -> None:
    """Accept a complete list containing only the kernel-managed EA namespace."""
    offset = 0
    while offset + _EA_HEADER.size <= len(data):
        next_entry, _, name_length, value_length = _EA_HEADER.unpack_from(data, offset)
        name_start = offset + _EA_HEADER.size
        name_end = name_start + name_length
        entry_end = name_end + 1 + value_length
        name = data[name_start:name_end]
        if (entry_end > len(data) or data[name_end] != 0 or b"\0" in name
                or len(name) <= len(_KERNEL_EA_PREFIX) or not name.upper().startswith(_KERNEL_EA_PREFIX)):
            break
        if not next_entry and len(data) - entry_end < 4:
            return
        if next_entry % 4 or offset + next_entry < entry_end:
            break
        offset += next_entry
    raise ProjectProposalError("project_write_metadata_unsupported")


class _WindowsFiles:
    """Expose the narrow set of Windows handle operations used by the publisher."""

    def __init__(self):
        """Load local filesystem APIs only when running on Windows."""
        if os.name != "nt":
            raise ProjectProposalError("project_write_platform_unsupported")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll")
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        handle, word, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        native_info = (handle, ctypes.POINTER(_IoStatus), pointer, wintypes.ULONG, ctypes.c_int)
        self.create = _bind(kernel, "CreateFileW", handle, wintypes.LPCWSTR, word, word, pointer, word, word, handle)
        self.close = _bind(kernel, "CloseHandle", wintypes.BOOL, handle)
        self.get_info = _bind(kernel, "GetFileInformationByHandleEx", wintypes.BOOL, handle, ctypes.c_int, pointer, word)
        self.set_info = _bind(kernel, "SetFileInformationByHandle", wintypes.BOOL, handle, ctypes.c_int, pointer, word)
        self.drive_type = _bind(kernel, "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)
        self.volume = _bind(kernel, "GetVolumeInformationByHandleW", wintypes.BOOL, handle, wintypes.LPWSTR,
                            word, pointer, pointer, pointer, wintypes.LPWSTR, word)
        self.nt_create = _bind(nt, "NtCreateFile", wintypes.LONG, ctypes.POINTER(handle), word,
                               ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatus), pointer,
                               word, word, word, word, pointer, word)
        self.nt_set = _bind(nt, "NtSetInformationFile", wintypes.LONG, *native_info)
        self.nt_query = _bind(nt, "NtQueryInformationFile", wintypes.LONG, *native_info)
        self.nt_query_ea = _bind(nt, "NtQueryEaFile", wintypes.LONG, handle, ctypes.POINTER(_IoStatus), pointer,
                                 word, wintypes.BOOLEAN, pointer, word, pointer, wintypes.BOOLEAN)
        self.dos_error = _bind(nt, "RtlNtStatusToDosError", wintypes.ULONG, wintypes.LONG)
        self.get_security = _bind(security, "GetKernelObjectSecurity", wintypes.BOOL, handle, word, pointer, word,
                                  ctypes.POINTER(word))

    def _check_native(self, status):
        """Raise an OS error for a failed native call."""
        if status < 0:
            raise ctypes.WinError(self.dos_error(status))

    @contextmanager
    def directory(self, path, *, traverse=False):
        """Pin a directory and permit native relative renames through a traversable handle."""
        access = 0x80 | (0x20 if traverse else 0)  # Read attributes and optional traversal.
        handle = self.create(str(path), access, _SHARE_READ | _SHARE_WRITE, None, _OPEN_EXISTING,
                             _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield handle
        finally:
            self.close(handle)

    def inspect_directory(self, handle, expected):
        """Verify the opened directory identity without following a reparse point."""
        attributes, identity = _AttributeTag(), _FileId()
        self._get(handle, 9, attributes)  # FileAttributeTagInfo
        self._get(handle, 18, identity)  # FileIdInfo
        if (not attributes.attributes & 0x10 or attributes.attributes & 0x400
                or (identity.volume, int.from_bytes(identity.identifier, "little")) != expected):
            raise ProjectTargetConflict("path_changed")

    def require_ntfs(self, anchor, parent):
        """Admit only a fixed local NTFS volume."""
        name = ctypes.create_unicode_buffer(32)
        if (self.drive_type(anchor) != 3
                or not self.volume(parent, None, 0, None, None, None, name, len(name))
                or name.value != "NTFS"):
            raise ProjectProposalError("project_write_platform_unsupported")

    def file(self, parent, name, *, create=False, restore_times=False):
        """Open an exact adjacent file or exclusively create a delete-on-close stage."""
        import msvcrt

        length = len(_leaf_bytes(name))
        buffer = ctypes.create_unicode_buffer(name)
        leaf = _UnicodeString(length, ctypes.sizeof(buffer), ctypes.addressof(buffer))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(leaf), 0x40, None, None)
        handle = wintypes.HANDLE()
        options = _OPEN_REPARSE_POINT | 0x40 | 0x20  # Non-directory, synchronous I/O.
        self._check_native(self.nt_create(
            ctypes.byref(handle), _READ | _DELETE | _SYNCHRONIZE | (_WRITE if create else 0) | (0x100 if restore_times else 0),
            ctypes.byref(attributes), ctypes.byref(_IoStatus()), None, 0x80 if create else 0,
            _SHARE_READ, 2 if create else 1, options | (0x1000 if create else 0), None, 0,
        ))
        try:
            descriptor = msvcrt.open_osfhandle(handle.value, os.O_BINARY | (os.O_RDWR if create else os.O_RDONLY))
        except BaseException:
            self.close(handle)
            raise
        try:
            return os.fdopen(descriptor, "r+b" if create else "rb", buffering=0)
        except BaseException:
            os.close(descriptor)
            raise

    @staticmethod
    def handle(file):
        """Resolve the Windows handle owned by an open Python file."""
        import msvcrt

        return msvcrt.get_osfhandle(file.fileno())

    def _get(self, handle, kind, value):
        """Read bounded metadata for an open handle."""
        if not self.get_info(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _set(self, file, kind, value):
        """Change metadata on a verified handle only."""
        if not self.set_info(self.handle(file), kind, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())

    def security(self, file):
        """Read a bounded owner, group, discretionary ACL, and integrity label descriptor."""
        descriptor = ctypes.create_string_buffer(MAX_SECURITY_DESCRIPTOR_BYTES)
        length = wintypes.DWORD()
        if (not self.get_security(self.handle(file), 0x17, descriptor, len(descriptor), ctypes.byref(length))
                or not 0 < length.value <= len(descriptor)):
            raise ProjectProposalError("project_write_metadata_unsupported")
        return descriptor.raw[:length.value]

    def require_plain_data(self, file):
        """Reject named streams and non-kernel extended attributes a replacement would lose."""
        handle = self.handle(file)
        metadata = wintypes.ULONG()
        stream_buffer = ctypes.create_string_buffer(256)
        try:
            self._check_native(self.nt_query(
                handle, ctypes.byref(_IoStatus()), ctypes.byref(metadata), ctypes.sizeof(metadata), 7,
            ))  # FileEaInformation
            self._get(handle, 7, stream_buffer)  # FileStreamInfo
        except OSError:
            raise ProjectProposalError("project_write_metadata_unsupported") from None
        if metadata.value:
            self._require_only_kernel_eas(handle)
        stream = _StreamInfo.from_buffer(stream_buffer)
        name = stream_buffer.raw[_StreamInfo.name.offset:_StreamInfo.name.offset + stream.length]
        if stream.next or name != "::$DATA".encode("utf-16-le"):
            raise ProjectProposalError("project_write_metadata_unsupported")

    def _require_only_kernel_eas(self, handle):
        """Query all EA entries together and reject incomplete or failed enumeration."""
        buffer = ctypes.create_string_buffer(_MAX_EA_BYTES)
        io = _IoStatus()
        status = self.nt_query_ea(handle, ctypes.byref(io), buffer, len(buffer), False, None, 0, None, True)
        if status != 0 or not 0 < io.information <= len(buffer):
            raise ProjectProposalError("project_write_metadata_unsupported")
        _require_kernel_eas(buffer.raw[:io.information])

    def set_attributes(self, file, attributes):
        """Set the supported attributes after writing the new bytes."""
        self._set(file, 0, _BasicInfo(attributes=attributes))

    def set_creation_time(self, file, nanoseconds):
        """Restore the approved creation time if a rollback reused another entry's name."""
        windows_ticks = nanoseconds // 100 + 116_444_736_000_000_000
        self._set(file, 0, _BasicInfo(creation=windows_ticks))

    def keep_stage(self, file):
        """Clear the kernel's delete-on-close flag once the journal owns the stage."""
        self._set(file, 21, wintypes.DWORD(0x8))  # FileDispositionInfoEx, ON_CLOSE without DELETE.

    def remove(self, file):
        """Mark only the opened file for deletion when its handle closes."""
        self._set(file, 4, wintypes.BOOL(True))  # FileDispositionInfo

    def rename(self, file, name, *, parent=None):
        """Rename a verified source without replacement, optionally relative to a pinned directory."""
        encoded = _leaf_bytes(name)
        buffer = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(encoded))
        info = _RenameInfo.from_buffer(buffer)
        info.root = parent
        info.name_length = len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + _RenameInfo.name.offset, encoded, len(encoded))
        self._check_native(self.nt_set(
            self.handle(file), ctypes.byref(_IoStatus()), buffer, len(buffer), 10,
        ))  # FileRenameInformation with a relative leaf and optional RootDirectory.


def require_edit_volume(root: Path) -> None:
    """Check the Workspace volume without creating files or requesting write access."""
    api = _WindowsFiles()
    with api.directory(root) as directory:
        api.require_ntfs(root.anchor, directory)


def _verify_open_file(file, path, expected, digest):
    """Verify the exact directory entry, locked file identity, and bounded bytes before use."""
    info, _ = _read_verified_file(file, path, expected, digest)
    return file_identity(info)


def _read_verified_file(file, path, expected, digest):
    """Return the same handle metadata and bytes used for the bounded digest check."""
    original = os.fstat(file.fileno())
    if (is_link(original) or not stat.S_ISREG(original.st_mode) or original.st_nlink != 1
            or (expected is not None and file_identity(original) != expected)
            or original.st_size > MAX_TARGET_BYTES
            or str(final_handle_path(file.fileno(), path)) != str(path)
            or signature(path.lstat()) != signature(original)):
        raise ProjectTargetConflict("file_changed")
    file.seek(0)
    data = read_bounded(file, MAX_TARGET_BYTES)
    if (len(data) != original.st_size or sha256(data).hexdigest() != digest
            or signature(os.fstat(file.fileno())) != signature(original)
            or signature(path.lstat()) != signature(original)):
        raise ProjectTargetConflict("file_changed")
    return original, data


def _pin_parent(api, files, reader, base, *, traverse=False):
    """Hold and verify every ancestor for an approved directory entry."""
    target = reader.root / base.path
    for path, expected in zip(reversed(target.parents), base.parents, strict=True):
        parent = files.enter_context(api.directory(path, traverse=traverse and path == target.parent))
        api.inspect_directory(parent, expected)
    api.require_ntfs(target.anchor, parent)
    reader.check_recovery_parent(base)
    return parent


def _open_plain_original(api, files, parent, target, base):
    """Hold an exact ordinary text file with supported NTFS metadata."""
    original = files.enter_context(api.file(parent, target.name, restore_times=True))
    info, data = _read_verified_file(original, target, base.file_identity, base.content_sha256)
    attributes = base.file_identity[5]
    if (not attributes or attributes & ~SUPPORTED_FILE_ATTRIBUTES or base.path.casefold() == WORKSPACE_IGNORE_FILE):
        raise ProjectProposalError("project_write_metadata_unsupported")
    api.require_plain_data(original)
    return original, CheckpointEntry(base, data, api.security(original), info.st_mtime_ns)


def _verify_vacancy(reader, base):
    """Confirm vacancy relative to the same verified parent and exclusion policy."""
    current = reader.capture_absence()
    if current.path != base.path or current.parents != base.parents:
        raise ProjectTargetConflict("path_changed")
    if current.policy != base.policy:
        raise ProjectTargetConflict("access_changed")


def _plain_security_digest(api, file):
    """Hash the security descriptor after verifying supported NTFS metadata."""
    attrs = file_identity(os.fstat(file.fileno()))[5]
    if not attrs or attrs & ~SUPPORTED_FILE_ATTRIBUTES:
        raise ProjectProposalError("project_write_metadata_unsupported")
    api.require_plain_data(file)
    return sha256(api.security(file)).hexdigest()


class WindowsProjectRename:
    """Move one exact NTFS file between two pinned directory entries without replacement."""

    def __init__(self, reader: ProjectTargetReader, base: ProjectTargetRevision,
                 destination_reader: ProjectTargetReader, destination: ProjectVacantRevision):
        """Hold both approved names and reject a move across a volume or authority boundary."""
        if (not isinstance(base, ProjectTargetRevision) or not isinstance(destination, ProjectVacantRevision)
                or base.workspace != destination.workspace or base.policy != destination.policy
                or base.path.casefold() == destination.path.casefold()
                or base.file_identity[0] != destination.parents[-1][0]):
            raise ProjectProposalError("proposal_scope_changed")
        require_change_target(base.path, b"")
        require_change_target(destination.path, b"")
        self.api = _WindowsFiles()
        self.files = ExitStack()
        self.checkpoint_entries: tuple[CheckpointEntry, ...] = ()
        self.reader, self.base = reader, base
        self.destination_reader, self.destination = destination_reader, destination
        self.source_path = reader.root / base.path
        self.destination_path = destination_reader.root / destination.path

    def __enter__(self):
        """Own the native directory and file handles until the operation finishes."""
        return self

    def __exit__(self, *error):
        """Release both directory chains and the original file handle."""
        self.checkpoint_entries = ()
        return self.files.__exit__(*error)

    def pin_parents(self, *, publishing=False):
        """Pin both chains, requesting traversal on the destination parent only for publication."""
        self.source_parent = _pin_parent(self.api, self.files, self.reader, self.base)
        self.destination_parent = _pin_parent(self.api, self.files, self.destination_reader, self.destination, traverse=publishing)
        self.check_scope()

    def check_scope(self):
        """Revalidate the parent chains and policy at both approved entries."""
        self.reader.check_recovery_parent(self.base)
        self.destination_reader.check_recovery_parent(self.destination)

    def prepare(self) -> str:
        """Hold the approved source and verify the destination before reserving both names."""
        self.pin_parents(publishing=True)
        self.original, entry = _open_plain_original(self.api, self.files, self.source_parent, self.source_path, self.base)
        self.destination_reader.verify_absence(self.destination)
        self.check_scope()
        self.checkpoint_entries = (entry, CheckpointEntry(self.destination))
        return sha256(entry.security).hexdigest()

    def _verify_original(self, file, path, attempt):
        """Confirm the exact original's identity, bytes, and supported security metadata."""
        _verify_open_file(file, path, self.base.file_identity, self.base.content_sha256)
        if _plain_security_digest(self.api, file) != attempt.security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")

    def publish(self, attempt):
        """Move the held file to the pinned destination and verify both resulting names."""
        if (attempt.kind != "rename" or attempt.status != "pending" or attempt.base != self.base
                or attempt.destination != self.destination or attempt.artifact_id is not None):
            raise ProjectProposalError("project_write_stage_changed")
        self._verify_original(self.original, self.source_path, attempt)
        self.check_scope()
        self.destination_reader.verify_absence(self.destination)
        self.api.rename(self.original, self.destination_path.name, parent=self.destination_parent)
        self.check_scope()
        actual = _verify_open_file(self.original, self.destination_path, None, self.base.content_sha256)
        expected = self.base.file_identity
        if actual[:2] == expected[:2] and actual[3:] == expected[3:] and actual[2] != expected[2]:
            self.api.set_creation_time(self.original, expected[2])
        try:
            self._verify_original(self.original, self.destination_path, attempt)
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified("original_metadata_unverified") from None
        _verify_vacancy(self.reader, self.base)
        self.check_scope()

    @staticmethod
    def _entry(path):
        """Observe occupancy and file identity without following or reading a competing entry."""
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    def inspect(self, attempt) -> tuple[str, str]:
        """Reconcile both names without moving, replacing, or deleting any entry."""
        self.pin_parents()
        source, destination = self._entry(self.source_path), self._entry(self.destination_path)
        identity = self.base.file_identity[:2]
        if source == destination == identity or (source != identity and destination != identity):
            self.check_scope()
            return "needs_recovery", "rename_original_unverified"
        at_source = source == identity
        parent = self.source_parent if at_source else self.destination_parent
        path = self.source_path if at_source else self.destination_path
        try:
            original = self.files.enter_context(self.api.file(parent, path.name))
            self._verify_original(original, path, attempt)
        except ProjectProposalError:
            return "needs_recovery", "original_metadata_unverified"
        except (OSError, ProjectReadError):
            return "needs_recovery", "rename_original_unverified"
        if at_source:
            if self._entry(self.destination_path) is None:
                _verify_vacancy(self.destination_reader, self.destination)
                result = "unchanged", "base_verified"
            else:
                result = "unchanged", "publication_target_occupied"
        elif self._entry(self.source_path) is None:
            _verify_vacancy(self.reader, self.base)
            result = "applied", "rename_verified"
        else:
            result = "needs_recovery", "rename_source_occupied"
        self.check_scope()
        return result


class WindowsProjectWrite:
    """Hold the verified parent and write handles across the journal reservation."""

    def __init__(self, reader: ProjectTargetReader, base, artifact_id):
        """Bind one NTFS operation to the approved target and adjacent artifact names."""
        if not isinstance(artifact_id, str) or not PROJECT_WRITE_ARTIFACT_ID.fullmatch(artifact_id):
            raise ProjectProposalError("project_write_stage_changed")
        self.api = _WindowsFiles()
        self.reader = reader
        self.base = base
        self.artifact_id = artifact_id
        self.restoration_base: ProjectVacantRevision | None = None
        self.restoration_source_id: str | None = None
        self.files = ExitStack()
        self.checkpoint_entries: tuple[CheckpointEntry, ...] = ()
        self.target = reader.root / base.path
        self.stage_path = self.target.with_name(f"{PROJECT_WRITE_ARTIFACT_PREFIX}{artifact_id}.stage")
        self.parked = self.target.with_name(f"{PROJECT_WRITE_ARTIFACT_PREFIX}{artifact_id}.original")

    def __enter__(self):
        """Own all handles until publication or recovery exits."""
        return self

    def __exit__(self, *error):
        """Close native handles and discard any stage that the journal did not adopt."""
        self.checkpoint_entries = ()
        return self.files.__exit__(*error)

    def pin_parent(self):
        """Hold and verify each ancestor before opening any file relative to its parent."""
        self.parent = _pin_parent(self.api, self.files, self.reader, self.base)

    def check_scope(self):
        """Recheck the approved parent and the policy without opening the target by path."""
        self.reader.check_recovery_parent(self.base)

    def open_edit_target(self):
        """Verify the original file and supported metadata without creating a stage."""
        if not isinstance(self.base, ProjectTargetRevision):
            raise ProjectProposalError("proposal_scope_changed")
        self.pin_parent()
        self.original, entry = _open_plain_original(self.api, self.files, self.parent, self.target, self.base)
        self.original_security = entry.security
        self.checkpoint_entries = (entry,)

    def stage_edit(self, replacement, result_sha256):
        """Create and flush the replacement while holding the exact original file."""
        self.open_edit_target()
        attributes = self.base.file_identity[5]
        check_local_cancelled()
        self.stage = self.files.enter_context(self.api.file(self.parent, self.stage_path.name, create=True))
        if self.stage.write(replacement) != len(replacement):
            raise ProjectProposalError("project_write_stage_changed")
        self.api.set_attributes(self.stage, attributes)
        os.fsync(self.stage.fileno())
        self._check_metadata(self.stage)
        return _verify_open_file(self.stage, self.stage_path, None, result_sha256)

    def stage_create(self, replacement: bytes, result_sha256: str) -> tuple[tuple, str]:
        """Stage exact new text under the verified parent with its inherited security."""
        if not isinstance(self.base, ProjectVacantRevision):
            raise ProjectProposalError("proposal_scope_changed")
        if len(replacement) > MAX_EDIT_BYTES or b"\0" in replacement or sha256(replacement).hexdigest() != result_sha256:
            raise ProjectProposalError("project_write_stage_changed")
        try:
            replacement.decode("utf-8")
        except UnicodeError:
            raise ProjectProposalError("proposal_invalid_text") from None
        require_change_target(self.base.path, replacement)
        self.pin_parent()
        self.reader.verify_absence(self.base)
        check_local_cancelled()
        self.stage = self.files.enter_context(self.api.file(self.parent, self.stage_path.name, create=True))
        if self.stage.write(replacement) != len(replacement):
            raise ProjectProposalError("project_write_stage_changed")
        os.fsync(self.stage.fileno())
        security = self._plain_security_digest(self.stage)
        identity = _verify_open_file(self.stage, self.stage_path, None, result_sha256)
        self.reader.verify_absence(self.base)
        self.checkpoint_entries = (CheckpointEntry(self.base),)
        return identity, security

    def _plain_security_digest(self, file) -> str:
        """Verify the supported plain metadata and hash the security descriptor."""
        return _plain_security_digest(self.api, file)

    def _verify_creation_file(self, file, path, attempt):
        """Verify the recorded file identity, contents, and inherited security."""
        identity = _verify_open_file(file, path, attempt.replacement_identity, attempt.result_sha256)
        if self._plain_security_digest(file) != attempt.security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")
        return identity

    def prepare_delete(self) -> str:
        """Hold the approved original and obtain its verified security digest before reservation."""
        require_change_target(self.base.path, b"")
        self.open_edit_target()
        return sha256(self.original_security).hexdigest()

    def prepare_restoration(self, source, vacant: ProjectVacantRevision) -> str:
        """Hold the retained deletion original and verify its current vacant destination."""
        if (source.kind != "delete" or source.base != self.base or source.artifact_id != self.artifact_id
                or not same_persistent_project_entry(vacant, self.base)):
            raise ProjectProposalError("project_undo_target_changed")
        self.original = self.open_deleted_original(source)
        self.reader.verify_absence(vacant)
        self.restoration_base = vacant
        self.restoration_source_id = source.id
        return source.security_sha256

    def _verify_deletion_file(self, file, path, attempt):
        """Verify the exact original's identity, contents, and security at either owned name."""
        _verify_open_file(file, path, self.base.file_identity, self.base.content_sha256)
        if self._plain_security_digest(file) != attempt.security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")

    def _check_metadata(self, file):
        """Require the stage and original to retain the supported security and stream metadata."""
        self.api.require_plain_data(file)
        if self.api.security(file) != self.original_security:
            raise ProjectProposalError("project_write_metadata_unsupported")

    def publish(self, attempt):
        """Place and verify the replacement or restore the original into a vacant entry."""
        if attempt.kind == "create":
            self._publish_create(attempt)
            return
        if attempt.kind == "delete":
            self._publish_delete(attempt)
            return
        if attempt.kind == "restore":
            self._publish_restoration(attempt)
            return
        if (attempt.kind != "edit" or attempt.base != self.base
                or attempt.artifact_id != self.artifact_id or attempt.status != "pending"):
            raise ProjectProposalError("project_write_stage_changed")
        if attempt.security_sha256 is not None and sha256(self.original_security).hexdigest() != attempt.security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")
        self.check_scope()
        _verify_open_file(self.original, self.target, self.base.file_identity, self.base.content_sha256)
        _verify_open_file(self.stage, self.stage_path, attempt.replacement_identity, attempt.result_sha256)
        self._check_metadata(self.original)
        self._check_metadata(self.stage)
        self.api.keep_stage(self.stage)
        self.api.rename(self.original, self.parked.name)
        try:
            self.check_scope()
            _verify_open_file(self.original, self.parked, self.base.file_identity, self.base.content_sha256)
            self.api.rename(self.stage, self.target.name)
        except (OSError, ProjectReadError):
            if attempt.security_sha256 is not None:
                self.restore(self.original, security_sha256=attempt.security_sha256)
            else:
                self.restore(self.original)
            raise
        self.check_scope()
        self._verify_placed(attempt, self.stage)
        _verify_open_file(self.original, self.parked, self.base.file_identity, self.base.content_sha256)
        try:
            self._check_metadata(self.original)
            self._check_metadata(self.stage)
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified() from None

    def _publish_create(self, attempt):
        """Place the journal-owned stage without replacing any newly occupied name."""
        if attempt.base != self.base or attempt.artifact_id != self.artifact_id or attempt.status != "pending":
            raise ProjectProposalError("project_write_stage_changed")
        self._verify_creation_file(self.stage, self.stage_path, attempt)
        self.reader.verify_absence(self.base)
        self.api.keep_stage(self.stage)
        self.check_scope()
        self.api.rename(self.stage, self.target.name)
        self.check_scope()
        # NTFS can tunnel the creation time of a recently removed destination.
        actual = _verify_open_file(self.stage, self.target, None, attempt.result_sha256)
        expected = attempt.replacement_identity
        if actual[:2] == expected[:2] and actual[3:] == expected[3:] and actual[2] != expected[2]:
            self.api.set_creation_time(self.stage, expected[2])
        try:
            self._verify_creation_file(self.stage, self.target, attempt)
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified() from None

    def _publish_delete(self, attempt):
        """Remove the approved entry by parking its original under a journal-owned name."""
        if attempt.base != self.base or attempt.artifact_id != self.artifact_id or attempt.status != "pending":
            raise ProjectProposalError("project_write_stage_changed")
        self._verify_deletion_file(self.original, self.target, attempt)
        self.check_scope()
        self.api.rename(self.original, self.parked.name)
        self.check_scope()
        actual = _verify_open_file(self.original, self.parked, None, self.base.content_sha256)
        expected = self.base.file_identity
        if actual[:2] == expected[:2] and actual[3:] == expected[3:] and actual[2] != expected[2]:
            self.api.set_creation_time(self.original, expected[2])
        try:
            self._verify_deletion_file(self.original, self.parked, attempt)
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified("original_metadata_unverified") from None
        self._verify_vacant_target()

    def _publish_restoration(self, attempt):
        """Move the reserved retained original into its verified name without replacement."""
        if (attempt.base != self.restoration_base or attempt.artifact_id != self.artifact_id
                or attempt.status != "pending" or attempt.undo_of is None
                or attempt.undo_of != self.restoration_source_id):
            raise ProjectProposalError("project_write_stage_changed")
        self._verify_creation_file(self.original, self.parked, attempt)
        self.reader.verify_absence(attempt.base)
        self.restore(self.original)
        try:
            self._verify_creation_file(self.original, self.target, attempt)
            self.check_scope()
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified("original_metadata_unverified") from None

    def _verify_vacant_target(self):
        """Check that the approved name is absent under the same parent and policy."""
        _verify_vacancy(self.reader, self.base)

    def verify_creation_stage(self, attempt) -> bool:
        """Confirm a private creation stage or its absence under the pinned parent."""
        try:
            file = self.api.file(self.parent, self.stage_path.name)
        except FileNotFoundError:
            return False
        with file:
            self._verify_creation_file(file, self.stage_path, attempt)
        return True

    def inspect_creation(self, attempt) -> tuple[str, str]:
        """Classify current creation evidence without performing a filesystem change."""
        self.pin_parent()
        try:
            stage_exists = self.verify_creation_stage(attempt)
        except (OSError, ProjectReadError, ProjectProposalError):
            return "needs_recovery", "creation_stage_unverified"
        try:
            occupied = self.target.lstat()
        except FileNotFoundError:
            self._verify_vacant_target()
            return "unchanged", "vacancy_verified"
        if (occupied.st_dev, occupied.st_ino) != attempt.replacement_identity[:2]:
            # A different entry is a collision even if the text reader cannot inspect its contents.
            self.check_scope()
            return "needs_recovery", "publication_target_occupied"
        current = self.reader.read().revision
        if current.path != self.base.path or current.parents != self.base.parents:
            raise ProjectTargetConflict("path_changed")
        if current.policy != self.base.policy:
            raise ProjectTargetConflict("access_changed")
        if current.file_identity[:2] != attempt.replacement_identity[:2] or current.content_sha256 != attempt.result_sha256:
            return "needs_recovery", "publication_target_occupied"
        if not attempt.matches_replacement_identity(current.file_identity):
            return "needs_recovery", "replacement_identity_unverified"
        if stage_exists:
            return "needs_recovery", "creation_stage_unverified"
        try:
            with self.api.file(self.parent, self.target.name) as placed:
                self._verify_creation_file(placed, self.target, attempt)
                self.check_scope()
        except ProjectProposalError:
            return "needs_recovery", ProjectWriteMetadataUnverified.code
        return "applied", "replacement_verified"

    def inspect_restoration(self, attempt) -> tuple[str, str]:
        """Classify a retained original's custody before or after an inverse move."""
        self.pin_parent()
        try:
            original = self.files.enter_context(self.api.file(self.parent, self.parked.name))
        except FileNotFoundError:
            parked = False
        except (OSError, ProjectReadError):
            return "needs_recovery", "parked_original_unverified"
        else:
            parked = True
            try:
                self._verify_creation_file(original, self.parked, attempt)
            except ProjectProposalError:
                return "needs_recovery", "original_metadata_unverified"
            except (OSError, ProjectReadError):
                return "needs_recovery", "parked_original_unverified"
        try:
            occupied = self.target.lstat()
        except FileNotFoundError:
            self._verify_vacant_target()
            return ("unchanged", "vacancy_verified") if parked else ("needs_recovery", "parked_original_unverified")
        same_identity = (occupied.st_dev, occupied.st_ino) == attempt.replacement_identity[:2]
        if parked:
            self.check_scope()
            # A distinct occupant cannot represent a move of the verified single-link original.
            return ("needs_recovery", "parked_original_unverified") if same_identity else ("unchanged", "publication_target_occupied")
        if not same_identity:
            self.check_scope()
            return "needs_recovery", "parked_original_unverified"
        try:
            restored = self.files.enter_context(self.api.file(self.parent, self.target.name))
            self._verify_creation_file(restored, self.target, attempt)
        except ProjectProposalError:
            return "needs_recovery", "original_metadata_unverified"
        except (OSError, ProjectReadError):
            return "needs_recovery", "replacement_identity_unverified"
        self.check_scope()
        if not self._absent(self.parked):
            return "needs_recovery", "parked_original_unverified"
        return "applied", "restoration_verified"

    def retained_original_size(self, attempt) -> int | None:
        """Measure the verified retained original under the already pinned parent."""
        try:
            file = self.api.file(self.parent, self.parked.name)
        except FileNotFoundError:
            return None
        with file:
            self._verify_deletion_file(file, self.parked, attempt)
            return os.fstat(file.fileno()).st_size

    def verify_deleted_original(self, attempt) -> bool:
        """Verify a retained deletion original or confirm its name is absent."""
        return self.retained_original_size(attempt) is not None

    def recovery_original_stamp(self) -> tuple | None:
        """Observe the private name without opening or changing an unverified artifact."""
        self.pin_parent()

        def observe() -> tuple | None:
            """Distinguish an absent artifact from an observable but potentially damaged entry."""
            try:
                info = self.parked.lstat()
            except FileNotFoundError:
                return None
            return file_identity(info), signature(info)

        before = observe()
        self.check_scope()
        if observe() != before:
            raise ProjectTargetConflict("file_changed")
        return before

    def recovery_artifact_stamp(self, kind: str) -> tuple | None:
        """Observe private artifact names for recovery acceptance without modifying any entry."""
        if kind in {"restore", "delete"}:
            return self.recovery_original_stamp()
        self.pin_parent()
        paths = (self.stage_path,) if kind == "create" else (self.stage_path, self.parked)

        def observe() -> tuple | None:
            """Capture stable stamps for every private artifact name belonging to this attempt."""
            stamps = []
            for path in paths:
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    stamps.append(None)
                else:
                    stamps.append((file_identity(info), signature(info)))
            if all(stamp is None for stamp in stamps):
                return None
            return stamps[0] if len(stamps) == 1 else tuple(stamps)

        before = observe()
        self.check_scope()
        if observe() != before:
            raise ProjectTargetConflict("file_changed")
        return before

    def inspect_deletion(self, attempt) -> tuple[str, str]:
        """Reconcile the original's custody and the approved name without writing either."""
        self.pin_parent()
        try:
            parked = self.verify_deleted_original(attempt)
        except ProjectProposalError:
            return "needs_recovery", "original_metadata_unverified"
        except (OSError, ProjectReadError):
            return "needs_recovery", "parked_original_unverified"
        try:
            occupied = self.target.lstat()
        except FileNotFoundError:
            self._verify_vacant_target()
            return ("applied", "deletion_verified") if parked else ("needs_recovery", "parked_original_unverified")
        if (occupied.st_dev, occupied.st_ino) != self.base.file_identity[:2]:
            self.check_scope()
            return "needs_recovery", "publication_target_occupied" if parked else "parked_original_unverified"
        if parked:
            return "needs_recovery", "parked_original_unverified"
        current = self.reader.read().revision
        if current.path != self.base.path or current.parents != self.base.parents:
            raise ProjectTargetConflict("path_changed")
        if current.policy != self.base.policy:
            raise ProjectTargetConflict("access_changed")
        try:
            with self.api.file(self.parent, self.target.name) as original:
                self._verify_deletion_file(original, self.target, attempt)
                self.check_scope()
        except ProjectProposalError:
            return "needs_recovery", "original_metadata_unverified"
        return "unchanged", "base_verified"

    def verify_applied_edit(self, attempt):
        """Recheck the installed edit even after the verified original has been cleaned up."""
        if not attempt.artifacts_cleaned_at:
            self.verify_published_metadata(attempt)
            return
        self.pin_parent()
        with self.api.file(self.parent, self.target.name) as destination:
            self._verify_placed(attempt, destination)
            digest = self._plain_security_digest(destination)
            if attempt.security_sha256 is not None and digest != attempt.security_sha256:
                raise ProjectWriteMetadataUnverified()
            self.check_scope()

    def verify_published_metadata(self, attempt):
        """Reopen the exact placed pair and verify the metadata before recovering an applied result."""
        self.pin_parent()
        with (self.api.file(self.parent, self.target.name) as destination,
              self.api.file(self.parent, self.parked.name) as original):
            self._verify_placed(attempt, destination)
            _verify_open_file(original, self.parked, self.base.file_identity, self.base.content_sha256)
            self.api.require_plain_data(original)
            self.api.require_plain_data(destination)
            original_security = self.api.security(original)
            if (self.api.security(destination) != original_security
                    or (attempt.security_sha256 is not None and sha256(original_security).hexdigest() != attempt.security_sha256)):
                raise ProjectWriteMetadataUnverified()
            self.check_scope()

    def _verify_placed(self, attempt, file):
        """Match the staged result while allowing the recorded NTFS creation-time tunnel."""
        current = _verify_open_file(file, self.target, None, attempt.result_sha256)
        if not attempt.matches_replacement_identity(current):
            raise ProjectTargetConflict("file_changed")

    def restore(self, original, *, security_sha256=None):
        """Restore a verified parked original only if the kernel finds the original name vacant."""
        if not isinstance(self.base, ProjectTargetRevision):
            raise ProjectProposalError("project_write_recovery_changed")
        self.check_scope()
        _verify_open_file(original, self.parked, self.base.file_identity, self.base.content_sha256)
        if security_sha256 is not None and self._plain_security_digest(original) != security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")
        self.api.rename(original, self.target.name)
        expected = self.base.file_identity
        restored = _verify_open_file(original, self.target, None, self.base.content_sha256)
        if restored[:2] == expected[:2] and restored[3:] == expected[3:] and restored[2] != expected[2]:
            self.api.set_creation_time(original, expected[2])
        _verify_open_file(original, self.target, expected, self.base.content_sha256)
        if security_sha256 is not None:
            try:
                if self._plain_security_digest(original) != security_sha256:
                    raise ProjectProposalError("project_write_metadata_unsupported")
            except ProjectProposalError:
                raise ProjectWriteMetadataUnverified("original_metadata_unverified") from None

    def open_parked(self, *, security_sha256=None):
        """Hold and verify the journal's original before committing a restore decision."""
        if not isinstance(self.base, ProjectTargetRevision):
            raise ProjectProposalError("project_write_recovery_changed")
        self.pin_parent()
        original = self.files.enter_context(self.api.file(self.parent, self.parked.name, restore_times=True))
        _verify_open_file(original, self.parked, self.base.file_identity, self.base.content_sha256)
        if security_sha256 is not None and self._plain_security_digest(original) != security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")
        return original

    def open_deleted_original(self, attempt):
        """Hold the retained deletion original for a reviewed recovery action."""
        self.pin_parent()
        original = self.files.enter_context(self.api.file(self.parent, self.parked.name, restore_times=True))
        self._verify_deletion_file(original, self.parked, attempt)
        return original

    def restore_deleted_original(self, attempt, original):
        """Restore the exact original during unresolved recovery, preserving its security."""
        if (attempt.kind != "delete" or attempt.status != "needs_recovery"
                or attempt.base != self.base or attempt.artifact_id != self.artifact_id):
            raise ProjectProposalError("project_write_recovery_changed")
        self._verify_deletion_file(original, self.parked, attempt)
        self.restore(original)
        try:
            self._verify_deletion_file(original, self.target, attempt)
        except ProjectProposalError:
            raise ProjectWriteMetadataUnverified("original_metadata_unverified") from None

    def clean(self, attempt):
        """Remove verified private files after settlement without touching the destination."""
        self.pin_parent()
        if attempt.kind == "create":
            return self.clean_creation_stage(attempt)
        if attempt.kind == "delete":
            return attempt.status == "unchanged" and self._absent(self.parked)
        if attempt.kind != "edit":
            return False
        self._clean_file(self.stage_path, attempt.replacement_identity, attempt.result_sha256,
                         security_sha256=attempt.security_sha256)
        if attempt.status == "applied" and not self._absent(self.parked):
            with self.api.file(self.parent, self.target.name) as destination:
                self._verify_placed(attempt, destination)
                self.api.require_plain_data(destination)
                security = self.api.security(destination)
                if attempt.security_sha256 is not None and sha256(security).hexdigest() != attempt.security_sha256:
                    raise ProjectProposalError("project_write_metadata_unsupported")
                self._clean_file(self.parked, self.base.file_identity, self.base.content_sha256,
                                 security=security)
        self.check_scope()
        return self._absent(self.stage_path) and self._absent(self.parked)

    def clean_creation_stage(self, attempt) -> bool:
        """Remove only the identified stage owned by a creation attempt."""
        try:
            file = self.api.file(self.parent, self.stage_path.name)
        except FileNotFoundError:
            return True
        with file:
            self._verify_creation_file(file, self.stage_path, attempt)
            self.check_scope()
            self.api.remove(file)
        self.check_scope()
        return self._absent(self.stage_path)

    def discard_deleted_original(self, attempt) -> bool:
        """Explicitly discard the verified retained original without touching the target."""
        if (attempt.kind != "delete" or attempt.discard_requested_at is None
                or not (attempt.status == "applied" or (attempt.status == "needs_recovery" and attempt.acknowledged_at is not None))
                or attempt.base != self.base or attempt.artifact_id != self.artifact_id):
            raise ProjectProposalError("project_write_recovery_changed")
        self.pin_parent()
        try:
            file = self.api.file(self.parent, self.parked.name)
        except FileNotFoundError:
            return True
        with file:
            self._verify_deletion_file(file, self.parked, attempt)
            self.check_scope()
            self.api.remove(file)
        self.check_scope()
        return self._absent(self.parked)

    @staticmethod
    def _absent(path):
        """Distinguish a vacant name from an inaccessible or substituted entry."""
        try:
            path.lstat()
        except FileNotFoundError:
            return True
        return False

    def _clean_file(self, path, identity, digest, *, security=None, security_sha256=None):
        """Verify a private file by handle and leave a replaced entry untouched."""
        try:
            file = self.api.file(self.parent, path.name)
        except FileNotFoundError:
            return
        with file:
            _verify_open_file(file, path, identity, digest)
            self.api.require_plain_data(file)
            if security is not None or security_sha256 is not None:
                actual = self.api.security(file)
                if ((security is not None and actual != security)
                        or (security_sha256 is not None and sha256(actual).hexdigest() != security_sha256)):
                    raise ProjectProposalError("project_write_metadata_unsupported")
            self.check_scope()
            self.api.remove(file)
