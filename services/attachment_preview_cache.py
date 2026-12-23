"""Reuse local attachment preparation between estimates of a changing draft."""

import stat
from collections import OrderedDict
from threading import Lock

from models.attachment import AttachmentSource
from services.attachment_errors import AttachmentError
from services.attachment_service import AttachmentService, PreparedAttachments
from services.project_access import ProjectAccess, ProjectReadError, is_link, signature
from services.workspace_service import WorkspaceAccessError


class AttachmentPreviewCache:
    """Keep a bounded in-memory cache of estimate inputs with file revision checks."""

    MAX_TEXT_BYTES = 16 * 1024 * 1024
    MAX_ENTRIES = 24

    def __init__(self) -> None:
        """Limit concurrent readers to a consistent view of cached entries."""
        self._lock = Lock()
        self._entries: OrderedDict[tuple, tuple[PreparedAttachments, int]] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def _key(service: AttachmentService, sources: list[AttachmentSource], first_number: int) -> tuple | None:
        """Identify the selected files, permissions and parser limits without reading contents."""
        revisions = []
        access: ProjectAccess | None = None
        try:
            for source in sources:
                if source.source == "workspace":
                    workspace = service.workspace
                    if (source.workspace_session_id, source.workspace_revision) != (workspace.session_id, workspace.revision):
                        return None
                    if workspace.root is None:
                        return None
                    if access is None:
                        access = ProjectAccess(
                            workspace.root, service._protected_paths(), options=workspace.read_options,
                        )
                        if access.root != workspace.root:
                            return None
                    path = access.resolve(source.path, policy=True)
                    label = (source, workspace.session_id, workspace.revision)
                else:
                    if service.store is None:
                        return None
                    original = service.store.get(str(source.attachment_id))
                    path = service.store.root / f"{source.attachment_id}.blob"
                    label = (source, original["filename"], original["sha256"])
                info = path.lstat()
                if is_link(info) or not stat.S_ISREG(info.st_mode) or (
                    source.source == "workspace" and info.st_nlink != 1
                ):
                    return None
                revisions.append((label, path, signature(info)))
        except (AttachmentError, OSError, ProjectReadError, WorkspaceAccessError):
            return None
        limits = tuple(getattr(service, name) for name in sorted(
            name for name in vars(AttachmentService) if name.startswith("MAX_")
        ))
        return (tuple(revisions), first_number, limits)

    def prepare(
        self, service: AttachmentService, sources: list[AttachmentSource], first_number: int = 1,
    ) -> PreparedAttachments:
        """Reuse unchanged text and visual counts, keeping encoded media out of the cache."""
        if not sources:
            return PreparedAttachments()
        key = self._key(service, sources, first_number)
        if key is not None:
            with self._lock:
                cached = self._entries.get(key)
                if cached is not None:
                    self._entries.move_to_end(key)
                    return cached[0]

        prepared = service.prepare_sources(sources, first_number=first_number)
        result = PreparedAttachments(
            content=[part if part["type"] == "input_text" else {"type": part["type"]}
                     for part in prepared.content],
            metadata=[{name: item[name] for name in ("reference", "size_bytes")}
                      for item in prepared.metadata],
            visual_tokens=prepared.visual_tokens,
        )
        size = sum(len(part.get("text", "")) * 4 for part in result.content)
        if key is not None and size <= self.MAX_TEXT_BYTES and key == self._key(service, sources, first_number):
            with self._lock:
                if key not in self._entries:
                    self._entries[key] = (result, size)
                    self._bytes += size
                    while self._bytes > self.MAX_TEXT_BYTES or len(self._entries) > self.MAX_ENTRIES:
                        _, (_, evicted) = self._entries.popitem(last=False)
                        self._bytes -= evicted
        return result
