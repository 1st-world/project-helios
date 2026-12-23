"""Validate Workspace paths for browsing, previews, project tools, and proposal targets.

Enforce root and file identity, path restrictions, and applicable read exclusions
at the application layer.
"""

import codecs
import hashlib
import json
import os
import re
import stat
from pathlib import Path, PureWindowsPath

from pathspec import GitIgnoreSpec

from models.workspace import WorkspaceReadOptions
from services.local_work import check_local_cancelled


WORKSPACE_IGNORE_FILE = ".heliosignore"
RECOVERY_COPY_PREFIX = "helios-recovered-"
RECOVERY_STAGE_PREFIX = ".helios-recovery-"
RECOVERY_DIRECTORY = re.compile(
    rf"(?:{re.escape(RECOVERY_COPY_PREFIX)}[0-9a-f]{{32}}|{re.escape(RECOVERY_STAGE_PREFIX)}[0-9a-z_]+)",
    re.IGNORECASE | re.ASCII,
)
PROJECT_WRITE_ARTIFACT_PREFIX = ".helios-write-"
PROJECT_WRITE_ARTIFACT_ID = re.compile(r"[0-9a-f]{32}")
_PROJECT_WRITE_ARTIFACT = re.compile(
    rf"{re.escape(PROJECT_WRITE_ARTIFACT_PREFIX)}{PROJECT_WRITE_ARTIFACT_ID.pattern}\.(?:stage|original)",
    re.IGNORECASE | re.ASCII,
)
SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
REGISTRY_STAGE_PREFIXES = (".helios-profiles-", ".helios-settings-")


def _is_private_artifact_path(path: Path) -> bool:
    """Identify paths reserved for application recovery folders and write artifacts."""
    return any(RECOVERY_DIRECTORY.fullmatch(part) or _PROJECT_WRITE_ARTIFACT.fullmatch(part) for part in path.parts)


class ProjectReadError(ValueError):
    """Report a stable tool error without exposing host paths or file contents."""

    def __init__(self, code: str, *, reason: str | None = None) -> None:
        """Keep the diagnostic safe for MCP tool results and application logs."""
        self.code = code
        self.reason = reason
        super().__init__(code)


def signature(info: os.stat_result) -> tuple:
    """Identify a file revision without reading its entire contents."""
    # Windows fstat/stat disagree on deprecated ctime; birthtime has stable semantics.
    created = info.st_birthtime_ns if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created)


def project_file_version(revision: tuple) -> str:
    """Represent the same file metadata in both bounded reads and target snapshots."""
    return hashlib.sha256(json.dumps(revision).encode()).hexdigest()


def is_link(info: os.stat_result) -> bool:
    """Recognize symbolic links and all Windows reparse points, including junctions."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def directory_identity(directory: Path) -> tuple[tuple[int, int], ...]:
    """Identify a directory and each ancestor without following links or junctions."""
    identities = []
    for path in (*reversed(directory.parents), directory):
        info = path.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError("Storage directory is not an ordinary directory.")
        identities.append((info.st_dev, info.st_ino))
    return tuple(identities)


def normalize_host_path(path: Path) -> Path:
    """Normalize Windows extended-length drive/UNC paths and reject device namespaces."""
    if os.name != "nt":
        return path
    raw = str(path)
    if raw.startswith("\\\\.\\"):
        raise ValueError("Windows device paths are not supported.")
    if raw.startswith("\\\\?\\"):
        rest = raw[4:]
        if rest[:4].upper() == "UNC\\":
            unc = rest[4:]
            server, sep, remainder = unc.partition("\\")
            share = remainder.partition("\\")[0]
            if not server or not sep or not share or server in {".", "?"}:
                raise ValueError("Unsupported Windows UNC path.")
            normalized = Path("\\\\" + unc)
        elif len(rest) >= 3 and rest[0].isascii() and rest[0].isalpha() and rest[1:3] == ":\\":
            normalized = Path(rest)
        else:
            raise ValueError("Unsupported Windows extended path.")
        if (str(normalized).startswith(("\\\\?\\", "\\\\.\\"))
                or not normalized.drive or not normalized.root or not normalized.is_absolute()):
            raise ValueError("Unsupported Windows extended path.")
        return normalized
    return path


def final_handle_path(fd: int, fallback: Path) -> Path:
    """Resolve an opened Windows handle before reading bytes through it."""
    if os.name != "nt":
        return fallback.resolve(strict=True)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    function = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    function.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    function.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = function(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not length or length >= len(buffer):
        raise ProjectReadError("file_identity_unavailable")
    try:
        normalized = normalize_host_path(Path(buffer.value))
    except ValueError:
        raise ProjectReadError("file_identity_unavailable") from None
    if not normalized.is_absolute():
        raise ProjectReadError("file_identity_unavailable")
    return normalized


class ProjectAccess:
    """Pin one root and combine optional exclusions with immutable host boundaries."""

    POLICY_BYTES = 64 * 1024

    def __init__(
        self, root: Path, protected: list[Path], *,
        options: WorkspaceReadOptions | None = None,
    ) -> None:
        """Capture trusted host paths without creating or traversing a workspace."""
        try:
            candidate = normalize_host_path(root)
        except ValueError:
            raise ProjectReadError("workspace_required") from None
        if not candidate.is_absolute():
            raise ProjectReadError("workspace_required")
        try:
            self.root = normalize_host_path(candidate.resolve(strict=True))
            info = self.root.lstat()
        except (OSError, ValueError):
            raise ProjectReadError("workspace_required") from None
        if not stat.S_ISDIR(info.st_mode) or is_link(info):
            raise ProjectReadError("workspace_required")
        normalized_protected = []
        for path in protected:
            try:
                normalized_protected.append(normalize_host_path(normalize_host_path(path).resolve()))
            except (OSError, RuntimeError, ValueError):
                raise ProjectReadError("protected_path") from None
        self.protected = tuple(normalized_protected)
        if self._runtime(self.root) or any(part.casefold() == ".git" for part in self.root.parts):
            raise ProjectReadError("protected_path")
        self.identity = (info.st_dev, info.st_ino)
        self.options = options or WorkspaceReadOptions()
        self._cached_policy: tuple[tuple, GitIgnoreSpec, str] | None = None
        self._empty_policy = GitIgnoreSpec.from_lines([])

    def check_root(self) -> None:
        """Reject a disconnected, replaced, or linked root before every operation."""
        check_local_cancelled()
        try:
            info = self.root.lstat()
            if is_link(info) or (info.st_dev, info.st_ino) != self.identity:
                raise ProjectReadError("workspace_changed")
        except OSError:
            raise ProjectReadError("workspace_changed") from None

    @staticmethod
    def normalize(value: str) -> str:
        """Accept portable relative paths without Windows aliases or traversal."""
        if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
                or "\\" in value or ":" in value or value.startswith("/")
                or any(char in value for char in '<>"|?*')
                or PureWindowsPath(value).drive):
            raise ProjectReadError("invalid_project_path")
        parts = value.split("/")
        if any(part == ".." or part.endswith((" ", ".")) and part != "." for part in parts):
            raise ProjectReadError("invalid_project_path")
        reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(
            f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
        ), *(f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "¹²³")}
        if any(part.split(".")[0].rstrip(" .").upper() in reserved for part in parts):
            raise ProjectReadError("invalid_project_path")
        return "/".join(part for part in parts if part not in {"", "."}) or "."

    def _runtime(self, path: Path) -> bool:
        """Protect host stores and their backups, staging files, and sidecars."""
        if _is_private_artifact_path(path):
            return True
        name = path.name.casefold()
        parent = path.parent
        ancestors = path.parents
        # JSON registries stage writes by payload key even when their filenames differ.
        registry_stage = name.endswith(".tmp") and name.startswith(REGISTRY_STAGE_PREFIXES)
        for protected in self.protected:
            if path == protected or protected in ancestors:
                return True
            if parent != protected.parent:
                continue
            protected_name = protected.name.casefold()
            if (registry_stage or name.startswith(protected_name + ".")
                    or any(name == protected_name + suffix for suffix in SQLITE_SIDECAR_SUFFIXES)):
                return True
        return False

    def _canonical_path(self, path: Path) -> Path:
        """Keep the filesystem's spelling while rejecting short aliases and redirects."""
        try:
            resolved = normalize_host_path(path.resolve(strict=True))
        except ValueError:
            raise ProjectReadError("outside_workspace") from None
        if not resolved.is_relative_to(self.root):
            raise ProjectReadError("outside_workspace")
        if resolved != path:
            raise ProjectReadError("aliased_path")
        return resolved

    def _policy(self) -> tuple[tuple | None, GitIgnoreSpec, str | None]:
        """Load bounded UTF-8 ignore rules, failing closed on unsafe policy files."""
        path = self.root / WORKSPACE_IGNORE_FILE
        try:
            info = path.lstat()
        except FileNotFoundError:
            self._cached_policy = None
            return None, self._empty_policy, None
        except OSError:
            raise ProjectReadError("ignore_policy_unavailable", reason="unreadable") from None
        if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ProjectReadError("ignore_policy_unavailable", reason="unsafe_file")
        version = signature(info)
        cached = self._cached_policy
        if cached is not None and cached[0] == version:
            return cached
        try:
            with self.open_file(path, policy=True) as source:
                data = source.read(self.POLICY_BYTES + 1)
                if len(data) > self.POLICY_BYTES:
                    raise ProjectReadError("ignore_policy_unavailable", reason="too_large")
                if signature(os.fstat(source.fileno())) != version:
                    raise ProjectReadError("ignore_policy_unavailable", reason="changed")
                text = data.decode("utf-8-sig")
                if any((ord(char) < 32 and char not in "\t\r\n") or ord(char) == 127 for char in text):
                    raise ProjectReadError("ignore_policy_unavailable", reason="invalid_control")
                rules = GitIgnoreSpec.from_lines(text.splitlines())
        except UnicodeError:
            raise ProjectReadError("ignore_policy_unavailable", reason="invalid_encoding") from None
        except (OSError, ValueError, re.error, RecursionError) as exc:
            if isinstance(exc, ProjectReadError) and exc.code == "ignore_policy_unavailable":
                raise
            reason = (
                "invalid_pattern"
                if isinstance(exc, (ValueError, re.error, RecursionError))
                and not isinstance(exc, ProjectReadError) else "unreadable"
            )
            raise ProjectReadError("ignore_policy_unavailable", reason=reason) from None
        self._cached_policy = version, rules, hashlib.sha256(data).hexdigest()
        return self._cached_policy

    def describe_policy(self) -> str:
        """Describe effective host exclusions without sending the policy file contents."""
        defaults = "hidden/system paths" if self.options.ignore_hidden else "none"
        return (
            "Exclusions: root .heliosignore (if present); "
            f"defaults: {defaults}. Git metadata, links and host runtime are always excluded."
        )

    def policy_status(self) -> dict:
        """Report the Helios policy status without exposing rule text or host paths."""
        try:
            version, _, _ = self._policy()
        except ProjectReadError as exc:
            return {"custom": {"status": "error", "reason": exc.reason or "unreadable"}}
        return {"custom": {"status": "ready" if version is not None else "missing"}}

    def resolve(self, value: str, *, policy: bool = False) -> Path:
        """Validate each path component and every applicable ignore policy."""
        self.check_root()
        name = self.normalize(value)
        current = self.root
        custom = self._empty_policy if policy else self._policy()[1]
        if name == ".":
            return self._canonical_path(current)
        for part in name.split("/"):
            child = current / part
            if self._runtime(child) or part.casefold() == ".git":
                raise ProjectReadError("protected_path")
            info = child.lstat()
            if is_link(info) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
                raise ProjectReadError("linked_path")
            current = self._canonical_path(child)
            if not policy:
                self._require_visible(current, info, custom)
        return current

    def _require_visible(self, path: Path, info: os.stat_result | None, custom: GitIgnoreSpec) -> None:
        """Check optional exclusions for an existing entry or a prospective plain file."""
        candidate = path.relative_to(self.root).as_posix()
        if info is not None and stat.S_ISDIR(info.st_mode):
            candidate += "/"
        custom_match = custom.check_file(candidate).include
        if custom_match is True:
            raise ProjectReadError("ignored_path")
        hidden = path.name.startswith(".") or bool(getattr(info, "st_file_attributes", 0) & 0x6)
        if custom_match is None and self.options.ignore_hidden and hidden:
            raise ProjectReadError("hidden_path")

    def resolve_vacant(self, value: str) -> Path:
        """Confirm an authorized missing file leaf under an existing, canonical parent."""
        name = self.normalize(value)
        if name == "." or name != value:
            raise ProjectReadError("invalid_project_path")
        parent_name, _, leaf = name.rpartition("/")
        parent = self.resolve(parent_name or ".")
        info = parent.lstat()
        if is_link(info):
            raise ProjectReadError("linked_path")
        if not stat.S_ISDIR(info.st_mode):
            raise ProjectReadError("directory_required")
        child = parent / leaf
        if self._runtime(child) or leaf.casefold() == ".git":
            raise ProjectReadError("protected_path")
        self._require_visible(child, None, self._policy()[1])
        try:
            child.lstat()
        except FileNotFoundError:
            return child
        raise ProjectReadError("project_target_exists")

    def policy_stamp(self) -> tuple:
        """Capture the active policy using the persisted target evidence layout."""
        self.check_root()
        version, _, digest = self._policy()
        # The retired Git option is false in compatible evidence records.
        return self.options.ignore_hidden, False, ((WORKSPACE_IGNORE_FILE, (version, digest)),)

    def open_file(self, path: Path, *, policy: bool = False, expected: os.stat_result | None = None):
        """Verify the opened identity and final location before allowing file reads."""
        name = path.relative_to(self.root).as_posix()
        checked = self.resolve(name, policy=policy)
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        descriptor = os.open(checked, flags)
        try:
            info = os.fstat(descriptor)
            final = final_handle_path(descriptor, checked)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or is_link(info) or final != checked
                    or (expected is not None and signature(info) != signature(expected))
                    or signature(info) != signature(checked.lstat())):
                raise ProjectReadError("file_changed")
            self.resolve(final.relative_to(self.root).as_posix(), policy=policy)
            self.resolve(name, policy=policy)
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

    def verify_read(self, path: Path, fd: int, expected: os.stat_result, *, policy: bool = False) -> None:
        """Require the selected path and open file to retain the same revision through the read."""
        current = self.resolve(path.relative_to(self.root).as_posix(), policy=policy)
        opened = os.fstat(fd)
        if (current != path or final_handle_path(fd, path) != path or opened.st_nlink != 1
                or signature(opened) != signature(expected) or signature(current.lstat()) != signature(expected)):
            raise ProjectReadError("file_changed")


class ProjectText:
    """Read bounded UTF-8 line fragments while retaining exact continuation positions."""

    def __init__(self, access: ProjectAccess, path: Path, fragment_bytes: int) -> None:
        """Open one validated file and capture its metadata revision and policy."""
        self.access = access
        self.path = path
        self.source = access.open_file(path)
        try:
            self.revision = signature(os.fstat(self.source.fileno()))
            self.policy = access.policy_stamp()
        except BaseException:
            self.source.close()
            raise
        self.version = project_file_version(self.revision)
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.line = 1
        self.column = 0
        self.fragment_bytes = fragment_bytes

    def check(self) -> None:
        """Detect path replacements, metadata changes, and altered ignore rules."""
        self.access.resolve(self.path.relative_to(self.access.root).as_posix())
        if (signature(self.path.lstat()) != self.revision
                or signature(os.fstat(self.source.fileno())) != self.revision
                or self.access.policy_stamp() != self.policy
                or not final_handle_path(self.source.fileno(), self.path).is_relative_to(self.access.root)):
            raise ProjectReadError("file_changed")

    def fragment(self) -> dict | None:
        """Return a bounded fragment without allocating a complete long line."""
        check_local_cancelled()
        pending = len(self.decoder.getstate()[0])
        start = self.source.tell() - pending
        data = self.source.readline(self.fragment_bytes)
        try:
            text = self.decoder.decode(data, final=not data)
        except UnicodeError:
            raise ProjectReadError("unsupported_text_encoding") from None
        if b"\x00" in data:
            raise ProjectReadError("binary_file")
        if not data and not text:
            return None
        end = self.source.tell() - len(self.decoder.getstate()[0])
        result = {
            "line": self.line, "column": self.column,
            "byte_start": start, "byte_end": end, "text": text,
        }
        if text.endswith("\n"):
            self.line += 1
            self.column = 0
        else:
            self.column += len(text)
        return result

    def close(self) -> None:
        """Release the file descriptor even after a partial or failed read."""
        self.source.close()
