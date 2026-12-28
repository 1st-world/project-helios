"""Coordinate reviewed file inverses with a separately persisted conversation prefix."""

import json
from hashlib import sha256

from services.local_work import check_local_cancelled
from services.project_proposal import ProjectProposalError
from services.project_undo import publish_project_undo, review_project_undo
from services.rewind_file_plan import _histories, review_file_plan


def fingerprint(value) -> str:
    """Bind a request or surviving branch without storing prompt text."""
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def prefix_hash(conversation, index: int, version: int) -> str:
    """Identify the saved result across a crash between the two stores."""
    return fingerprint([conversation.id, version, [m.to_dict() for m in conversation.messages[:index]]])


def receipt(journal, identity: str, request_hash: str) -> dict | None:
    """Read the exact request's outcomes even after its conversation version has advanced."""
    row = journal.connection.execute(
        "SELECT request_hash, conversation_id, state, steps FROM work_rewinds WHERE id=?", (identity,),
    ).fetchone()
    if not row:
        return None
    if row[0] != request_hash:
        raise ProjectProposalError("rewind_key_reused")
    if row[2] == "retired":
        raise ProjectProposalError("rewind_unavailable")
    steps = journal.rewind_steps(identity, *row[1:])
    return {"state": row[2], "steps": [
        {"id": step.id, "operation": step.kind, "paths": list(step.affected_paths), "status": step.status}
        for step in steps
    ]}


def transition(db, identity: str, state: str) -> None:
    """Persist a commit boundary before releasing local ownership."""
    with db:
        if not db.execute(
            "UPDATE work_rewinds SET state=? WHERE id=? AND state IN ('running','saving')", (state, identity),
        ).rowcount:
            raise ProjectProposalError("rewind_unavailable")


def check_rewind_storage(journal, *, deep: bool) -> None:
    """Verify rewind receipts and step links without modifying any record."""
    db = journal.connection
    query = "SELECT id, conversation_id, request_hash, prefix_hash, state, steps FROM work_rewinds"
    for identity, owner, request_hash, expected, state, raw in db.execute(query if deep else f"{query} LIMIT 0"):
        check_local_cancelled()
        for value in (identity, request_hash, expected):
            if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                raise ValueError("Invalid rewind digest.")
        if not isinstance(owner, str) or not owner:
            raise ValueError("Invalid rewind owner.")
        journal.rewind_steps(identity, owner, state, raw)


def reconcile_rewinds(journal, manager) -> set[str]:
    """Classify interrupted requests after native recovery without replaying either store."""
    db = journal.connection
    reconciled = set()
    for identity, owner, request_hash, expected, state in db.execute(
        "SELECT id, conversation_id, request_hash, prefix_hash, state FROM work_rewinds "
        "WHERE state IN ('running','saving')",
    ).fetchall():
        conversation = manager.get(owner)
        try:
            steps = receipt(journal, identity, request_hash)["steps"]
        except ProjectProposalError:
            steps = []
        saved = (state == "saving" and steps and all(step["status"] == "applied" for step in steps)
                 and conversation and manager.matches_saved_transcript(conversation)
                 and prefix_hash(conversation, len(conversation.messages), conversation.version) == expected)
        transition(db, identity, "completed" if saved else "interrupted")
        reconciled.add(owner)
    return reconciled


def _sources(journal, scope, changes):
    """Select outstanding writes in reverse order, including linked rename paths."""
    wanted = {write["id"] for run in scope["runs"] for write in run["writes"] if write["effect"] == "applied"}
    for key in tuple(wanted):
        source = journal.get(key)
        if source.kind == "create":
            while (inverse := journal.find_undo(source.id)) and inverse.status == "applied":
                source = inverse
            wanted.remove(key)
            wanted.add(source.id)
    ordered = [journal.get(key) for key, in journal.connection.execute(
        "SELECT id FROM work_project_writes WHERE conversation_id=? AND status='applied' ORDER BY rowid DESC",
        (scope["conversation_id"],),
    ) if key in wanted]
    paths = {item["path"].casefold() for item in changes}
    while True:
        before = len(paths)
        for source in ordered:
            names = {path.casefold() for path in source.affected_paths}
            if names & paths:
                paths.update(names)
        if len(paths) == before:
            break
    selected = [source for source in ordered if source.base.path.casefold() in paths]
    if not selected:
        raise ProjectProposalError("rewind_unavailable")
    for source in selected:
        journal.require_undo_source(source)
    return selected


async def execute_rewind(
    journal, scope, revision, identity, request_hash, expected_prefix, workspace_for, protected,
    edit_review, check_authority, refresh_draft, commit,
) -> dict:
    """Reserve all entries, validate each inverse and verify the full checkpoint before saving."""
    db = journal.connection
    if scope["reasons"] or not scope["paths"]:
        raise ProjectProposalError("rewind_file_plan_changed")
    try:
        paths = _histories(journal, scope)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ProjectProposalError("rewind_file_plan_changed") from None
    with journal.claim_rewind(identity, set(paths)):
        plan = await review_file_plan(journal, scope, workspace_for, protected)
        check_authority(initial=True)
        if plan["state"] != "ready" or plan["revision"] != revision or paths != _histories(journal, scope):
            raise ProjectProposalError("rewind_file_plan_changed")
        sources = _sources(journal, scope, plan["changes"])
        reviews = {source.id: edit_review(source) for source in sources}
        with db:
            db.execute("INSERT INTO work_rewinds VALUES (?, ?, ?, ?, 'running', '[]')",
                       (identity, scope["conversation_id"], request_hash, expected_prefix))
        committed = False
        applied = []
        try:
            for source in sources:
                # An earlier inverse may have installed a new NTFS identity at this name.
                current = _histories(journal, scope)
                key = source.destination_key or source.target_key
                review = await review_project_undo(
                    journal, source, workspace_for, protected, edit_review=reviews[source.id],
                    verify_entry=current[key].verify,
                )
                check_authority()
                if edit_review(source) != reviews[source.id]:
                    raise ProjectProposalError("rewind_review_changed")
                result = await publish_project_undo(
                    journal, review, workspace_for(), protected, check_authority=check_authority,
                )
                if result.status != "applied":
                    raise ProjectProposalError("rewind_incomplete")
                applied.append(result.id)
            await refresh_draft()
            final = await review_file_plan(journal, scope, workspace_for, protected)
            check_authority(final=True)
            if final["state"] != "none" or "revision" not in final:
                raise ProjectProposalError("rewind_verification_failed")
            progress = receipt(journal, identity, request_hash)
            if (not progress or progress["state"] != "running"
                    or [step["id"] for step in progress["steps"] if step["status"] == "applied"] != applied
                    or len(progress["steps"]) != len(applied)):
                raise ProjectProposalError("rewind_verification_failed")
            transition(db, identity, "saving")
            committed = commit()
            if not committed:
                raise ProjectProposalError("conversation_changed")
        finally:
            transition(db, identity, "completed" if committed else "interrupted")
    return receipt(journal, identity, request_hash)
