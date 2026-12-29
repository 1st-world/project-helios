"""Store summary-call usage in SQLite, including responses whose summaries are discarded."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from services.usage_store_calls import TOKEN_FIELDS, add_estimated_cost


class SummaryUsageStore:
    """Persist summary-call records independently of whether their memory is adopted."""

    def __init__(self, path: Path | None = None) -> None:
        """Open file-backed or in-memory SQLite storage and initialize its usage table."""
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path) if path else ":memory:")
        try:
            with self.connection:
                self.connection.execute(
                    "CREATE TABLE IF NOT EXISTS summary_usage (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
                )
        except BaseException:
            self.connection.close()
            raise
        self.recording_errors = 0
        self.read_errors = 0

    def record(self, **data: object) -> None:
        """Append a timestamped summary-call record within a database transaction."""
        data["recorded_at"] = datetime.now(timezone.utc).isoformat()
        with self.connection:
            self.connection.execute(
                "INSERT INTO summary_usage VALUES (?, ?)",
                (str(uuid4()), json.dumps(data, ensure_ascii=False, allow_nan=False)),
            )

    def records(self) -> Iterator[tuple[str, dict]]:
        """Normalize legacy rows consistently for aggregation and ledger migration."""
        self.read_errors = 0
        for record_id, raw in self.connection.execute(
            "SELECT id, data FROM summary_usage"
        ):
            try:
                record = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                self.read_errors += 1
                continue
            if not isinstance(record, dict):
                self.read_errors += 1
                continue
            status = record.get("status")
            if not isinstance(status, str) or not status.strip():
                record["status"] = "unknown"
            elif status in {"in_progress", "queued"}:
                # This store contains only finished attempts, even for older SDK responses.
                record["status"] = "failed"
            usage = record.get("usage")
            if isinstance(usage, dict):
                for key in TOKEN_FIELDS:
                    count = usage.get(key)
                    if count is not None and (type(count) is not int or count < 0):
                        usage[key] = None
                cost = usage.get("estimated_cost")
                if cost is not None and add_estimated_cost(0.0, cost) is None:
                    usage["estimated_cost"] = None
                if not isinstance(usage.get("usage_status"), str):
                    usage.pop("usage_status", None)
                if not isinstance(usage.get("cost_status"), str):
                    usage.pop("cost_status", None)
            elif usage is not None:
                record["usage"] = None
            yield record_id, record

    def totals(self, conversation_id: str | None = None) -> dict:
        """Aggregate usage and known costs while counting missing data and recording failures."""
        result = {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "known_estimated_cost": 0.0,
            "unknown_usage_calls": 0,
            "unknown_cost_calls": 0,
            "partial_cost_calls": 0,
            "unknown_uncached_input_calls": 0,
            "unknown_cache_read_calls": 0,
            "unknown_cache_write_calls": 0,
            "unknown_reasoning_calls": 0,
            "statuses": {},
            "recording_errors": self.recording_errors,
        }
        for _, record in self.records():
            if (
                conversation_id is not None
                and record.get("conversation_id") != conversation_id
            ):
                continue
            result["calls"] += 1
            status = record["status"]
            result["statuses"][status] = result["statuses"].get(status, 0) + 1
            usage = record.get("usage")
            if (
                usage is None
                or usage.get("usage_status") in {"partial", "unavailable"}
                or any(
                    usage.get(key) is None
                    for key in ("input_tokens", "output_tokens", "total_tokens")
                )
            ):
                result["unknown_usage_calls"] += 1
            if usage is not None:
                for key in ("input_tokens", "output_tokens", "total_tokens"):
                    if usage.get(key) is not None:
                        result[key] += usage[key]
            for key, unknown_key in (
                ("uncached_input_tokens", "unknown_uncached_input_calls"),
                ("cache_read_tokens", "unknown_cache_read_calls"),
                ("cache_write_tokens", "unknown_cache_write_calls"),
                ("reasoning_tokens", "unknown_reasoning_calls"),
            ):
                count = usage.get(key) if usage is not None else None
                if count is None:
                    result[unknown_key] += 1
                else:
                    result[key] += count
            subtotal = add_estimated_cost(
                result["known_estimated_cost"], usage.get("estimated_cost") if usage else None,
            )
            if subtotal is None:
                result["unknown_cost_calls"] += 1
            else:
                result["known_estimated_cost"] = subtotal
                if usage.get("cost_status") == "partial":
                    result["partial_cost_calls"] += 1
        result["recording_errors"] += self.read_errors
        result["known_estimated_cost"] = round(
            result["known_estimated_cost"], 8
        )
        return result

    def close(self) -> None:
        """Close the SQLite connection."""
        self.connection.close()
