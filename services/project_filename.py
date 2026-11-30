"""Validate caller-selected filename terms and apply literal matches."""

from unicodedata import normalize

from services.project_access import ProjectReadError


FILENAME_MATCH_MODES = ("exact", "contains")
MAX_FILENAME_ALTERNATIVES = 7


def _filename_key(name: str) -> str:
    """Fold case and equivalent Unicode spellings for literal fragment matching."""
    return normalize("NFC", name.casefold())


def filename_conditions(arguments: dict, normalize_path) -> tuple[str, tuple[str, ...]]:
    """Bind exact names or fragments to one mode, without accepting paths as terms."""
    mode = arguments.get("match", "exact")
    alternatives = arguments.get("alternatives", [])
    if (mode not in FILENAME_MATCH_MODES or not isinstance(alternatives, list)
            or len(alternatives) > MAX_FILENAME_ALTERNATIVES):
        raise ProjectReadError("invalid_filename")
    terms = (arguments.get("filename"), *alternatives)
    for term in terms:
        if (not isinstance(term, str) or not term or len(term.encode("utf-8")) > 4096
                or any(char in term for char in '/\\:*?<>"|')
                or any(ord(char) < 32 or ord(char) == 127 for char in term)):
            raise ProjectReadError("invalid_filename")
        if mode == "exact" and (term == "." or normalize_path(term) != term):
            raise ProjectReadError("invalid_filename")
    if mode == "contains":
        terms = tuple(_filename_key(term) for term in terms)
    return mode, terms


def matches_filename(filename: str, conditions: tuple[str, tuple[str, ...]]) -> bool:
    """Match a basename against any caller-supplied term once per file."""
    mode, terms = conditions
    if mode == "exact":
        return filename in terms
    key = _filename_key(filename)
    return any(term in key for term in terms)
