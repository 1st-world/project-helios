"""Review a saved conversation suffix and its verified file effects without applying changes."""

import json
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256

from models.conversation import Conversation
from services.checkpoint_evidence import committed_segments, verify_receipt_owner
from services.checkpoint_references import CheckpointReferences
from services.json_storage import decode_storage_json
from services.project_tools import PROJECT_CHANGE_FUNCTIONS
from services.project_write_journal import ProjectWriteAttempt
from services.storage_references import source_reference
from services.work_run_store import WorkContextUnavailableError, WorkRunStore, work_metadata_query


_TOOL_STEP_STATES = frozenset({
    "pending", "in_progress", "completed", "failed", "cancelled", "interrupted", "stopped", "superseded",
})


def _effect(source: ProjectWriteAttempt, children: dict[str, list[ProjectWriteAttempt]]) -> str:
    """Count only applied inverses, including restoration of an undone creation."""
    current = source
    effect = "applied"
    while True:
        if current.status == "unchanged":
            return "unknown" if children[current.id] else "unchanged"
        if current.status != "applied":
            return "unknown"
        applied = []
        for child in children[current.id]:
            if child.status == "applied":
                applied.append(child)
            elif child.status != "unchanged" or children[child.id]:
                return "unknown"
        if not applied:
            return effect
        if len(applied) != 1:
            return "unknown"
        current = applied[0]
        effect = "reverted" if effect == "applied" else "applied"


def _writes(store: WorkRunStore, run: dict) -> list[dict]:
    """Verify each dispatch and reconcile its inverse chain in journal order."""
    db = store.connection
    segments = committed_segments(db, run)
    sources = {}
    children = defaultdict(list)
    attempts = set()
    for identity, in db.execute("SELECT id FROM work_project_writes WHERE run_id=? ORDER BY rowid", (run["id"],)):
        attempt = store.write_journal.get(identity)
        verify_receipt_owner(store.write_journal, attempt, run, segments)
        attempts.add(identity)
        if attempt.undo_of:
            children[attempt.undo_of].append(attempt)
        else:
            key = (attempt.segment_id, attempt.response_id, attempt.call_id)
            if key in sources:
                raise ValueError("Duplicate write dispatch.")
            sources[key] = attempt
    if not children.keys() <= attempts:
        raise ValueError("Missing inverse source.")
    _verify_tool_steps(store, run, segments, sources)
    return [
        {"id": source.id, "operation": source.kind, "paths": list(source.affected_paths),
         "effect": _effect(source, children)}
        for source in sources.values()
    ]


def _verify_write_step(status: str, data: dict, approved: bool, receipt: ProjectWriteAttempt | None) -> None:
    """Distinguish unstarted requests from publication interrupted before tool settlement."""
    started = data.get("started", False)
    output = data.get("output")
    if (type(started) is not bool or (approved and "started" not in data)
            or (not started and receipt is not None)):
        raise ValueError("Invalid write dispatch marker.")
    if status == "completed":
        if (not approved or receipt is None or receipt.status != "applied"
                or decode_storage_json(output) != receipt.model_result()):
            raise ValueError("Unverified write result.")
        return
    if status == "failed" and output is not None:
        # A later recovery can settle the receipt differently from the original failure.
        result = decode_storage_json(output)
        if (not isinstance(result, dict) or not isinstance(result.get("error"), dict)
                or not isinstance(result["error"].get("code"), str)):
            raise ValueError("Unverified failed write.")
        if ("status" in result) != (receipt is not None):
            raise ValueError("Unverified journal outcome.")
        if approved and started and receipt is None:
            raise ValueError("Missing write receipt.")
        if receipt is not None:
            recorded = result["status"]
            if (recorded not in {"pending", "unchanged", "conflicted", "needs_recovery"}
                    or (recorded in {"unchanged", "conflicted"} and recorded != receipt.status
                        and receipt.status in {"applied", "unchanged"})
                    or result != replace(receipt, status=recorded).model_result()):
                raise ValueError("Unverified journal outcome.")
        return
    if output is not None:
        raise ValueError("Unexpected tool output before settlement.")
    if status in {"pending", "superseded"}:
        if started or receipt is not None:
            raise ValueError("Unstarted write has dispatch evidence.")
    elif (started or status == "in_progress") and (not approved or receipt is None):
        raise ValueError("Missing write approval or receipt.")


_MODEL_EMPTY_STATES = frozenset({"in_progress", "failed", "incomplete", "cancelled", "interrupted", "stopped"})


def _verified_calls(step_status: str, response: str | None, raw: str | None) -> tuple[list[dict], bool]:
    """Check the saved call list against the terminal output before trusting an empty list."""
    if raw is None:
        raise ValueError("Missing model response.")
    outcome = decode_storage_json(raw)
    calls = outcome["function_calls"]
    errors = outcome["protocol_errors"]
    output = outcome["output"]
    if (step_status not in {"completed", "failed", "incomplete"}
            or outcome["response_id"] != response
            or not isinstance(output, list) or any(not isinstance(item, dict) for item in output)
            or not isinstance(outcome["status"], str) or not outcome["status"]
            or not isinstance(calls, list) or not isinstance(errors, list)
            or any(not isinstance(error, str) or not error for error in errors)):
        raise ValueError("Unverified model response.")
    # Protocol rejection prevents dispatch even when raw output contains function calls.
    if errors:
        if calls:
            raise ValueError("Rejected model response contains dispatchable calls.")
        return [], True
    if outcome["status"] != step_status:
        raise ValueError("Model step status does not match saved outcome.")
    if step_status != "completed":
        if calls:
            raise ValueError("Non-completed model response contains dispatchable calls.")
        return [], True
    if calls and (not isinstance(response, str) or not response.strip()):
        raise ValueError("Invalid completed response.")
    seen = set()
    items = ((index, item) for index, item in enumerate(output) if item.get("type") == "function_call")
    for (index, item), call in zip(items, calls, strict=True):
        if (type(call["output_index"]) is not int or call["output_index"] != index
                or item.get("status") not in (None, "completed") or item.get("id") != call["item_id"]
                or call["call_id"] in seen
                or any(not isinstance(call[key], str) or not call[key].strip() or call[key] != item[key]
                       for key in ("call_id", "name", "arguments"))):
            raise ValueError("Model call does not match terminal output.")
        seen.add(call["call_id"])
    return calls, False


def _change_identity(call: dict) -> tuple:
    """Bind the saved arguments used for execution to the original JSON and item ID."""
    arguments = decode_storage_json(call["arguments"])
    if (not isinstance(arguments, dict)
            or json.dumps(arguments, sort_keys=True) != json.dumps(call["parsed_arguments"], sort_keys=True)):
        raise ValueError("Inconsistent change arguments.")
    return call["output_index"], call["item_id"], call["name"], call["arguments"]


def _requested_writes(store: WorkRunStore, run: dict, segments: set[str]) -> tuple[dict, set]:
    """Recover change calls and identify responses followed by another call in the same segment."""
    expected = {}
    continued = set()
    previous = {}
    terminal = False
    rows = store.connection.execute(
        "SELECT m.position, m.segment_id, m.status, m.response_id, m.outcome, s.position "
        "FROM model_steps m LEFT JOIN work_execution_segments s ON s.run_id=m.run_id AND s.id=m.segment_id "
        "WHERE m.run_id=? ORDER BY m.position",
        (run["id"],),
    )
    # Positions span the entire run, including abandoned handoff segments.
    for index, (position, segment, step_status, response, raw, segment_position) in enumerate(rows):
        if position != index or segment_position is None:
            raise ValueError("Missing model step.")
        if segment not in segments:
            continue
        if terminal:
            raise ValueError("Model step followed a terminal model failure.")
        if segment in previous:
            if previous[segment] is None:
                raise ValueError("Model step followed a final response in the same segment.")
            continued.add((segment, previous[segment]))
        if step_status in _MODEL_EMPTY_STATES and response is None and raw is None:
            if run["status"] == "completed":
                raise ValueError("Completed run contains an incomplete model step.")
            terminal = True
            continue
        calls, rejected = _verified_calls(step_status, response, raw)
        if rejected:
            if run["status"] == "completed":
                raise ValueError("Completed run contains a failed model step.")
            terminal = True
            continue
        previous[segment] = response if calls else None
        for call in calls:
            if call["name"] not in PROJECT_CHANGE_FUNCTIONS:
                continue
            key = (segment, response, call["call_id"])
            if key in expected:
                raise ValueError("Ambiguous change call.")
            expected[key] = _change_identity(call)
    return expected, continued


def _verify_tool_steps(
    store: WorkRunStore, run: dict, segments: set[str], sources: dict[tuple[str, str, str], ProjectWriteAttempt],
) -> None:
    """Cross-check recorded tool calls even when the journal no longer lists a write."""
    expected, continued = _requested_writes(store, run, segments)
    for segment, response, call, position, status, raw in store.connection.execute(
        "SELECT segment_id, response_id, call_id, position, status, data FROM tool_steps WHERE run_id=?",
        (run["id"],),
    ):
        data = decode_storage_json(raw)
        if (not isinstance(data, dict) or data.get("call_id") != call
                or type(data.get("output_index")) is not int or data["output_index"] != position
                or status not in _TOOL_STEP_STATES
                or not isinstance(data.get("name"), str) or not data["name"]):
            raise ValueError("Unverified tool step.")
        if (segment, response) in continued and status not in {"completed", "failed"}:
            raise ValueError("Model step preceded settlement of a tool request.")
        approval = data.get("approval")
        approved = (isinstance(approval, dict) and approval.get("decision") == "approve"
                    and isinstance(approval.get("change_review"), dict))
        key = (segment, response, call)
        if not approved and data["name"] not in PROJECT_CHANGE_FUNCTIONS and key not in expected:
            continue
        if expected.pop(key, None) != _change_identity(data):
            raise ValueError("Change call does not match the model response.")
        _verify_write_step(status, data, approved, sources.get(key))
    if expected:
        raise ValueError("Missing change tool step.")


def _scope(store: WorkRunStore, conversation: Conversation, index: int) -> dict:
    """Associate runs by stable prompt identity, regardless of answer adoption."""
    messages = conversation.messages
    turns = Counter(message.turn_id for message in messages if message.role == "user" and message.turn_id)
    all_answers = {message.run_id for message in messages if message.role == "assistant" and message.run_id}
    answers = {message.run_id for message in messages[index:] if message.role == "assistant" and message.run_id}
    db = store.connection
    owners = {row[0] for row in db.execute(
        "SELECT DISTINCT run_id FROM work_project_writes WHERE conversation_id=?", (conversation.id,),
    )}
    runs = []
    reasons = set()
    for identity, owner, status, raw, checkpoint, _ in db.execute(
        f"{work_metadata_query()} WHERE conversation_id=? ORDER BY rowid", (conversation.id,),
    ):
        try:
            run = store.decode_run(identity, owner, status, raw, has_checkpoint=bool(checkpoint))
            branch = source_reference(run, run["snapshot"])
            turn = branch.source.turn_id
            link = store.message_link(run, messages)
            adopted = link["assistant_index"] is not None
            release = run.get("checkpoint_release")
            if (release and release["state"] == "released"
                    and CheckpointReferences.detached(run, messages, conversation.version)):
                owners.discard(identity)
                continue
            # A replaced turn with no confirmed or uncertain writes has no checkpoint release to record.
            if (turn and not turns[turn] and branch.version <= conversation.version
                    and identity not in all_answers and not release
                    and all(write["effect"] == "unchanged" for write in _writes(store, run))):
                if status == "completed" and not store.read_answer(run).strip():
                    raise ValueError("Unverified final answer.")
                owners.discard(identity)
                continue
            if (link["user_index"] is None or branch.version > conversation.version or release
                    or (adopted and status != "completed")
                    or (turn and turns[turn] != 1)):
                raise ValueError("Unverified branch.")
            owners.discard(identity)
            answers.discard(identity)
            if link["user_index"] < index:
                continue
            if status == "completed":
                answer = store.read_answer(run)
                if not answer.strip() or (adopted and answer != messages[link["assistant_index"]].content):
                    raise ValueError("Unverified final answer.")
            item = {"id": identity, "user_index": link["user_index"], "status": status,
                    "kind": run["kind"], "adopted": adopted, "writes": []}
            runs.append(item)
            item["writes"] = _writes(store, run)
            if item["writes"] and not turn:
                reasons.add("unverified_turn")
            if any(write["effect"] == "unknown" for write in item["writes"]):
                reasons.add("unresolved_write")
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError, WorkContextUnavailableError):
            reasons.add("unverified_history")
    if answers or owners:
        reasons.add("unverified_history")
    paths = dict.fromkeys(
        path for run in runs for write in run["writes"] if write["effect"] == "applied"
        for path in write["paths"]
    )
    return {
        "conversation_id": conversation.id, "version": conversation.version, "user_index": index,
        "turn_count": sum(message.role == "user" for message in messages[index:]),
        "runs": runs, "paths": list(paths), "reasons": sorted(reasons),
        "file_state": "unknown" if reasons else "changes" if paths else "none",
    }


def review_rewind(store: WorkRunStore, conversation: Conversation, index: int) -> dict:
    """Bind a read snapshot to the exact branch without expiring paused or pending work."""
    db = store.connection
    db.execute("SAVEPOINT rewind_review")
    try:
        scope = _scope(store, conversation, index)
    finally:
        db.execute("RELEASE rewind_review")
    digest = sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode())
    for message in conversation.messages:
        digest.update(json.dumps(message.to_dict(), sort_keys=True, separators=(",", ":")).encode())
    return {**scope, "revision": digest.hexdigest()}
