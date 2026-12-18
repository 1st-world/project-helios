"""Declare the fixed local MCP project-reading contract shared by host and server."""

import json
from copy import deepcopy
from pathlib import PurePath

from jsonschema import Draft202012Validator, ValidationError

from services.project_access import ProjectReadError
from services.project_filename import (
    FILENAME_MATCH_MODES, MAX_FILENAME_ALTERNATIVES, filename_conditions, matches_filename,
)

PROTOCOL_VERSION = "2026-07-28"
SERVER_VERSION = "0.1"
RESULT_CONTRACT_VERSION = "0.1"
FUNCTION_PREFIX = "helios_project_"
PROJECT_EDIT_FUNCTION = FUNCTION_PREFIX + "edit_file"
PROJECT_CREATE_FUNCTION = FUNCTION_PREFIX + "create_file"
PROJECT_DELETE_FUNCTION = FUNCTION_PREFIX + "delete_file"
PROJECT_RENAME_FUNCTION = FUNCTION_PREFIX + "rename_file"
PROJECT_CHANGE_KINDS = {
    PROJECT_EDIT_FUNCTION: "edit", PROJECT_CREATE_FUNCTION: "create", PROJECT_DELETE_FUNCTION: "delete", PROJECT_RENAME_FUNCTION: "rename",
}
PROJECT_CHANGE_FUNCTIONS = tuple(PROJECT_CHANGE_KINDS)
TOOL_NAMES = ("list_files", "search_filename", "search_text", "read_file")
TOOL_PROGRESS_UNITS = {"search_filename": "files", "search_text": "bytes", "read_file": "bytes"}
MAX_TOOL_ARGUMENT_BYTES = 16 * 1024
INTEGER = {"type": "integer", "minimum": 0}
LINE = {"type": "integer", "minimum": 1}
VERSION = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
POSITION = {
    "type": "object", "properties": {"line": LINE, "column": INTEGER, "byte_offset": INTEGER},
    "required": ["line", "column", "byte_offset"], "additionalProperties": False,
}
ITEM_SCHEMAS = {
    "list_files": {
        "type": "object", "properties": {"path": {"type": "string"},
                                             "type": {"enum": ["file", "directory"]}},
        "required": ["path", "type"], "additionalProperties": False,
    },
    "search_text": {
        "type": "object", "properties": {
            "path": {"type": "string"}, "line": LINE, "column": INTEGER,
            "text": {"type": "string"}, "snippet_column": INTEGER,
            "snippet_is_partial": {"type": "boolean"}, "file_version": VERSION,
        },
        "required": ["path", "line", "column", "text", "snippet_column",
                     "snippet_is_partial", "file_version"], "additionalProperties": False,
    },
    "read_file": {
        "type": "object", "properties": {
            "line": LINE, "column": INTEGER, "byte_start": INTEGER,
            "byte_end": INTEGER, "text": {"type": "string"},
        },
        "required": ["line", "column", "byte_start", "byte_end", "text"],
        "additionalProperties": False,
    },
}
COUNTS = {"type": "object", "propertyNames": {"pattern": "^[a-z_]+$"},
          "additionalProperties": INTEGER}
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "contract_version": {"const": RESULT_CONTRACT_VERSION},
        "scope": {"type": "string"},
        "items": {"type": "array", "maxItems": 256,
                  "items": {"oneOf": list(ITEM_SCHEMAS.values())}},
        "next_cursor": {"type": ["string", "null"], "pattern": "^[a-f0-9]{32}$"},
        "complete": {"type": "boolean"}, "omissions": COUNTS,
        "bytes_processed": INTEGER,
        "file_version": VERSION, "order": {"enum": ["filesystem", "traversal"]},
        "requested_range": {
            "type": "object", "properties": {"start_line": LINE, "line_count": LINE},
            "required": ["start_line", "line_count"], "additionalProperties": False,
        },
        "reached_eof": {"type": "boolean"},
        "next_position": {"anyOf": [POSITION, {"type": "null"}]},
        "omission_totals": COUNTS,
        "policy": {"type": "string"},
        "error": {"type": "object", "properties": {"code": {"type": "string", "pattern": "^[a-z_]+$"}},
                  "required": ["code"], "additionalProperties": False},
    },
    "required": ["contract_version"], "additionalProperties": False,
    "oneOf": [
        {"required": ["scope", "items", "next_cursor", "complete", "omissions",
                      "bytes_processed", "order", "policy", "omission_totals"], "not": {"required": ["error"]}},
        {"required": ["error"], "not": {"required": ["items"]}},
    ],
}


def tool_definitions() -> list[dict]:
    """Return fresh fixed schemas with no host-path or permission-expansion parameter."""
    common = {
        "path": {"type": "string", "default": ".", "maxLength": 4096},
        "cursor": {"type": ["string", "null"], "default": None,
                   "pattern": "^[a-f0-9]{32}$"},
    }
    definitions = []
    descriptions = {
        "list_files": "List the immediate files and subdirectories under `path` in filesystem order.",
        "search_filename": (
            "Find filenames within `path` and its subdirectories. "
            "The default `exact` value for `match` compares full names with case sensitivity. "
            "Set `match` to `contains` for case-insensitive literal filename fragments. "
            "In one traversal, return files matching `filename` or any term in `alternatives`."
        ),
        "search_text": (
            "Search inside visible, nonignored UTF-8 files for a case-sensitive literal `query`. "
            "Collect matches locally up to the work and result limits. A non-null `next_cursor` marks a partial result."
        ),
        "read_file": (
            "Read lines from a UTF-8 file at the Workspace-relative `path` in bounded fragments. "
            "Columns are zero-based Unicode positions and `byte_end` is exclusive."
        ),
    }
    for name in TOOL_NAMES:
        properties = deepcopy(common)
        required = []
        if name == "read_file":
            properties.update({
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "line_count": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
            })
            required = ["path"]
        else:
            properties["page_size"] = {
                "type": "integer", "minimum": 1,
                "maximum": 256 if name == "list_files" else 128,
                "default": 100 if name == "list_files" else 20,
            }
        if name == "search_text":
            properties["query"] = {"type": "string", "minLength": 1, "maxLength": 4096}
            required = ["query"]
        elif name == "search_filename":
            properties["filename"] = {
                "type": "string", "minLength": 1, "maxLength": 4096, "pattern": r"^[^/\\]+$",
            }
            properties["match"] = {"type": "string", "enum": list(FILENAME_MATCH_MODES), "default": "exact"}
            properties["alternatives"] = {
                "type": "array", "items": deepcopy(properties["filename"]),
                "maxItems": MAX_FILENAME_ALTERNATIVES,
            }
            required = ["filename"]
        definitions.append({
            "name": name, "description": descriptions[name],
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False},
            "outputSchema": deepcopy(OUTPUT_SCHEMA),
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                            "idempotentHint": False, "openWorldHint": False},
        })
    return definitions


def validate_arguments(name: str, arguments: dict) -> None:
    """Check the tool schema and serialized byte limit before starting local work."""
    definition = next((item for item in tool_definitions() if item["name"] == name), None)
    if definition is None:
        raise ProjectReadError("unknown_tool")
    try:
        Draft202012Validator(definition["inputSchema"]).validate(arguments)
        size = len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (ValidationError, TypeError, ValueError):
        raise ProjectReadError("invalid_arguments") from None
    if size > MAX_TOOL_ARGUMENT_BYTES:
        raise ProjectReadError("mcp_argument_limit")


def validate_result(name: str, arguments: dict, payload: dict, normalize) -> None:
    """Check returned ranges and relative paths before retaining a local tool result."""
    try:
        Draft202012Validator(OUTPUT_SCHEMA).validate(payload)
        if "error" in payload:
            if set(payload) != {"contract_version", "error"}:
                raise ValueError()
            return
        scope = normalize(arguments.get("path", "."))
        if (payload["scope"] != scope
                or payload["complete"] != (payload["next_cursor"] is None)
                or payload["order"] != ("filesystem" if name == "list_files" else "traversal")):
            raise ValueError()
        scope_path = PurePath(scope)
        filename_query = filename_conditions(arguments, normalize) if name == "search_filename" else None
        item_schema = ITEM_SCHEMAS["list_files" if name == "search_filename" else name]
        for item in payload["items"]:
            Draft202012Validator(item_schema).validate(item)
            if "path" in item:
                path = normalize(item["path"])
                if path != item["path"] or path == ".":
                    raise ValueError()
                item_path = PurePath(path)
                if not item_path.is_relative_to(scope_path):
                    raise ValueError()
                if name == "list_files" and item_path.parent != scope_path:
                    raise ValueError()
                if filename_query is not None and (
                    item["type"] != "file" or not matches_filename(item_path.name, filename_query)
                ):
                    raise ValueError()
            if name == "search_text":
                offset = item["column"] - item["snippet_column"]
                query = arguments["query"]
                if offset < 0 or item["text"][offset:offset + len(query)] != query:
                    raise ValueError()
            if name == "read_file":
                start, count = arguments.get("start_line", 1), arguments.get("line_count", 200)
                if (not start <= item["line"] < start + count
                        or item["byte_end"] - item["byte_start"] != len(item["text"].encode("utf-8"))):
                    raise ValueError()
        if name == "read_file":
            if (not {"file_version", "requested_range", "reached_eof", "next_position"} <= payload.keys()
                    or payload["requested_range"] != {
                        "start_line": arguments.get("start_line", 1),
                        "line_count": arguments.get("line_count", 200),
                    }):
                raise ValueError()
        elif {"file_version", "requested_range", "reached_eof", "next_position"} & payload.keys():
            raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeError, ValidationError):
        raise ProjectReadError("mcp_invalid_tool_result") from None
