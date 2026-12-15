"""Bounded, observation-protected agent file tools shared with sandbox_manager.

API: AgentFileTools(service).execute(name, args, *, owner=trusted_run_id,
chat_flow_id=trusted_pipeline_key). Never obtain either identity from model args.
Files are shared within a flow; observations are isolated by (owner, flow, path).
Relative/absolute paths stay within that flow. Persistent access is explicit
shared:tools/... (see SandboxService.SHARED_DIRECTORIES). is_shared_write lets
an outer credential gate recognize writes; it does not grant authorization.

read: 1-based offset/limit lines; column is a 0-based Unicode character offset
for an oversized single line. Follow next_offset/next_column until None.
Displayed text is LF-normalized (the result reports the on-disk eol) and the
page self-limits to max_output_bytes, so a returned page always passes the
runtime output gate; the observation is registered only afterwards.
write: existing files need a complete observed version (sequential pages count).
The file's own line endings are restored on disk, so a full overwrite cannot
flip a CRLF file to LF.
edit: requires an observed version, but loads the COMPLETE bounded file itself.
Matching happens on LF-normalized text when the whole file uses one EOL style
and the original EOL is restored on write; mixed-EOL files stay byte-exact.
Exact matching is tried first; only then whitespace/punctuation tolerance that
never relaxes uniqueness, and the result reports match_mode. Failures name
candidate lines instead of a bare "not found". One call may carry several
edits[] applied in order and written atomically. Results carry a bounded diff
snippet so no follow-up read is needed.
expected_version is optional, but when present must match the owner's observation.
Successful writes/edits advance the owner observation for sequential edits.
For concurrent work, pass expected_version explicitly; other owners keep their
stale observation. Editing a partial read does not grant full-overwrite access.
Binary/image files return metadata only; non-UTF-8 files report not_utf8 with an
actionable hint for read AND edit (never a read_required loop).
Search is bounded, reports truncation explicitly, and has no implicit spill files.
Python regex runs ONLY in a killable child process with a hard timeout.
Locks coordinate this service in-process; arbitrary external writers must still
cooperate (the final version recheck is not an OS compare-and-swap primitive).
"""
from __future__ import annotations

import asyncio
import bisect
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from neobot_app.runtime.sandbox_service import (
    MAX_TEXT_READ_BYTES,
    SandboxService,
    detect_file_type,
)

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SEARCH_BYTES = 8 * 1024 * 1024
MAX_SCAN_ENTRIES = 10000
MAX_SCAN_FILES = 2000
MAX_SEARCH_SECONDS = 5.0
REGEX_TIMEOUT_SECONDS = 2.0
MAX_OBSERVATIONS = 4096

#: Mirrors agent.tools.max_output_bytes; the runtime passes its own value in.
DEFAULT_MAX_OUTPUT_BYTES = 262144
#: Bytes kept aside for the read envelope (path/version/keys) so a page fits.
READ_METADATA_RESERVE = 2048
MAX_EDITS_PER_CALL = 20
#: Above this many occurrences a single replace_all is applied in bulk and no
#: per-occurrence diff map is built (it would be unbounded on a large file).
MAX_RECORDED_REPLACEMENTS = 2000
DIFF_CONTEXT_LINES = 4
DIFF_MAX_LINES = 200
MAX_GITIGNORE_RULES = 200

#: Dependency/cache directories that are never worth scanning by default.
#: Deliberately excludes names an agent may legitimately create (dist, build).
IGNORED_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn", ".idea", ".vscode", ".cache", ".eggs", ".gradle",
    ".mypy_cache", ".next", ".nox", ".pytest_cache", ".ruff_cache", ".terraform",
    ".tox", ".venv", "__pycache__", "bower_components", "node_modules",
    "site-packages", "venv",
})

NOT_UTF8_MESSAGE = "File is not UTF-8 text; it cannot be read or edited as text"
NOT_UTF8_HINT = ("Do not read this file again. Convert it first with write_file_base64/"
                 "execute_command, or pick another target file.")

_CRLF, _LF, _CR = "\r\n", "\n", "\r"
_EOL_LABELS = {"crlf": "CRLF", "lf": "LF", "cr": "CR", "mixed": "mixed", "none": "no"}

_PUNCTUATION = str.maketrans({
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u2013": "-", "\u2014": "-", "\u2012": "-", "\u2015": "-",
    "\u00a0": " ", "\u3000": " ", "\u200b": "",
})

# Input/output are bounded by the parent; user regex never executes in its host.
_REGEX_WORKER = r'''
import json, re, sys
request = json.load(sys.stdin)
try:
    regex = re.compile(request["pattern"], re.I if request["ignore_case"] else 0)
except re.error as exc:
    print(json.dumps({"error": str(exc)}))
    raise SystemExit(0)
results = []
truncated = False
for path, text in request["files"]:
    for number, line in enumerate(text.splitlines(), 1):
        if regex.search(line):
            if len(results) >= request["limit"]:
                truncated = True
                break
            results.append({"path": path, "lineNumber": number,
                            "line": line[:500], "line_truncated": len(line) > 500})
    if truncated:
        break
print(json.dumps({"matches": results, "truncated": truncated}))
'''


class FileToolError(ValueError):
    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint


def _integer(args: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise FileToolError("invalid_argument", f"{key} must be {minimum}..{maximum}")
    return value


def _string(args: dict, key: str, default: Any = None) -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise FileToolError("invalid_argument", f"{key} must be a string")
    return value


def _pattern(value: str) -> str:
    value = value.replace("\\", "/")
    if not value or len(value) > 512 or value.startswith("/") or ":" in value or ".." in value.split("/"):
        raise FileToolError("invalid_pattern", "Use a relative glob without parent traversal (max 512 characters)")
    return value


def _matches(path: str, pattern: str) -> bool:
    # No slash means basename matching at any depth (DSH convention).
    if "/" not in pattern:
        return fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pattern)
    parts, patterns = path.split("/"), pattern.split("/")
    states = {0}
    for token in patterns:
        if token == "**":
            states = set(range(min(states), len(parts) + 1)) if states else set()
        else:
            states = {i + 1 for i in states if i < len(parts) and fnmatch.fnmatchcase(parts[i], token)}
    return len(parts) in states


# ── 换行（EOL）语义 ────────────────────────────────────────────────


def _detect_eol(text: str) -> str:
    """crlf | lf | cr | mixed | none (single-EOL files only are normalized)."""
    crlf = text.count(_CRLF)
    lf = text.count(_LF) - crlf
    cr = text.count(_CR) - crlf
    kinds = [name for name, count in (("crlf", crlf), ("lf", lf), ("cr", cr)) if count]
    if not kinds:
        return "none"
    return kinds[0] if len(kinds) == 1 else "mixed"


def _to_lf(text: str) -> str:
    return text.replace(_CRLF, _LF).replace(_CR, _LF)


def _restore_eol(text: str, eol: str) -> str:
    if eol == "crlf":
        return text.replace(_LF, _CRLF)
    if eol == "cr":
        return text.replace(_LF, _CR)
    return text


# ── 容错匹配（精确优先，唯一性不放松） ─────────────────────────────


def _normalize_punctuation(line: str) -> str:
    return line.translate(_PUNCTUATION)


#: Ordered degradation after an exact miss. No edit-distance fuzzing on purpose:
#: "close enough" replacements silently rewrite the wrong place.
LINE_MATCH_LEVELS = (
    ("rstrip", str.rstrip),
    ("trim", str.strip),
    ("normalized", _normalize_punctuation),
)


def _json_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _json_prefix(text: str, allowed: int) -> str:
    """Longest prefix of text whose JSON encoding fits into ``allowed`` bytes."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_len(text[:middle]) <= allowed:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _line_offsets(text: str) -> list[int]:
    """Start offset of every "\\n"-delimited line, plus the end sentinel."""
    offsets = [0]
    position = 0
    while True:
        found = text.find(_LF, position)
        if found < 0:
            break
        position = found + 1
        offsets.append(position)
    return offsets


def _line_of(offsets: list[int], position: int) -> int:
    return bisect.bisect_right(offsets, position) - 1


def _splice(text: str, replacements: list[tuple[int, int, str]]) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end, value in replacements:
        pieces.append(text[cursor:start])
        pieces.append(value)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _remap_ranges(applied: list[tuple[int, int]],
                  replacements: list[tuple[int, int, str]]) -> list[tuple[int, int]]:
    """Carry already-applied change ranges into the post-edit coordinate system."""
    deltas = [len(value) - (end - start) for start, end, value in replacements]
    new_spans: list[tuple[int, int]] = []
    shift = 0
    for (start, _end, value), delta in zip(replacements, deltas):
        new_spans.append((start + shift, start + shift + len(value)))
        shift += delta

    def remap(position: int) -> int:
        return position + sum(d for (s, e, _), d in zip(replacements, deltas) if e <= position)

    mapped: list[tuple[int, int]] = []
    for begin, finish in applied:
        start, end = remap(begin), remap(finish)
        for (s, e, _), (new_start, new_end) in zip(replacements, new_spans):
            if s < finish and e > begin:
                start, end = min(start, new_start), max(end, new_end)
        mapped.append((start, end))
    return mapped + new_spans


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _render_changes(text: str, ranges: list[tuple[int, int]]) -> tuple[str, bool, list[dict]]:
    """Numbered ±context snippet plus changed line ranges of the new content."""
    if not ranges:
        return "", False, []
    offsets = _line_offsets(text)
    lines = text.split(_LF)
    groups: list[list[int]] = []
    for start, end in sorted(_merge_ranges(ranges)):
        # Line numbers of the changed text itself: an empty range is an
        # insertion point, so it belongs to the line that starts there.
        first = _line_of(offsets, start)
        last = _line_of(offsets, max(start, end - 1))
        if groups and first <= groups[-1][1] + 1:
            groups[-1][1] = max(groups[-1][1], last)
        else:
            groups.append([first, last])
    output: list[str] = []
    truncated = False
    for first, last in groups:
        low, high = max(0, first - DIFF_CONTEXT_LINES), min(len(lines) - 1, last + DIFF_CONTEXT_LINES)
        for number in range(low, high + 1):
            if len(output) >= DIFF_MAX_LINES:
                truncated = True
                break
            marker = "+" if first <= number <= last else " "
            output.append(f"{marker}{number + 1:>5}|{lines[number]}")
        if truncated:
            break
    changed = [{"start": first + 1, "end": last + 1} for first, last in groups]
    return "\n".join(output), truncated, changed


def _line_replacement(new: str, ending: str) -> str:
    """Line-level replacement that keeps the replaced lines' own EOL bytes."""
    if new.endswith(_CRLF):
        value = new[:-2]
    elif new.endswith(_LF):
        value = new[:-1]
    else:
        value = new
    return value + ending if ending and value else value


class AgentFileTools:
    def __init__(self, sandbox_service: SandboxService, *,
                 max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
                 ignored_directories: frozenset[str] | None = None):
        self.sandbox = sandbox_service
        self.max_output_bytes = max(2048, int(max_output_bytes))
        self.ignored_directories = (IGNORED_DIRECTORIES if ignored_directories is None
                                    else frozenset(ignored_directories))

    def resolve_path(self, path: str, *, owner: str, chat_flow_id: str, write: bool = False) -> Path:
        """Public trusted path resolver for image/LSP and other caller adapters."""
        return self.sandbox.resolve_agent_path(path, owner=owner, chat_flow_id=chat_flow_id, write=write)

    @staticmethod
    def is_shared_write(name: str, args: dict, chat_flow_id: str | None = None) -> bool:
        return name in {"write", "edit", "write_file", "edit_file"} and str(
            args.get("file_path", args.get("path", ""))).startswith("shared:")

    @staticmethod
    def definitions() -> list[dict]:
        path = {"type": "string", "description": "Current-flow path, an absolute path inside a configured excluded workspace, or explicit shared:tools/..."}
        version = {"type": "string", "description": "Version returned by your last read"}
        edit_item = {"type": "object",
                     "properties": {"old_string": {"type": "string"}, "new_string": {"type": "string"},
                                    "replace_all": {"type": "boolean"}},
                     "required": ["old_string", "new_string"], "additionalProperties": False}
        schemas = {
            "read": ({"file_path": path, "offset": {"type": "integer", "minimum": 1},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
                      "column": {"type": "integer", "minimum": 0}}, ["file_path"],
                     "Read UTF-8 text as LF-normalized, self-bounded output; follow next_offset/next_column. "
                     "Images and binaries return metadata only."),
            "write": ({"file_path": path, "content": {"type": "string"}, "expected_version": version},
                      ["file_path", "content"],
                      "Atomic UTF-8 write that keeps the file's existing line endings. "
                      "Existing files require a complete prior read; empty content is valid."),
            "edit": ({"file_path": path, "old_string": {"type": "string"}, "new_string": {"type": "string"},
                      "replace_all": {"type": "boolean"}, "expected_version": version,
                      "edits": {"type": "array", "maxItems": MAX_EDITS_PER_CALL, "items": edit_item,
                                "description": "Several replacements applied in order, all-or-nothing"}},
                     ["file_path"],
                     "Edit complete UTF-8 file after read. Pass old_string/new_string, or edits[] for several "
                     "changes in one atomic write. old_string must be unique unless replace_all; line endings "
                     "match as LF and are restored; the result includes a diff snippet."),
            "glob": ({"path": path, "pattern": {"type": "string"},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ["pattern"],
                     "Find files only, newest first. Basename globs recurse. Skips dependency/cache dirs "
                     "and root .gitignore entries. Bounded scan reports truncation."),
            "grep": ({"path": path, "pattern": {"type": "string"}, "include": {"type": "string"},
                      "ignore_case": {"type": "boolean"}, "limit": {"type": "integer", "minimum": 1, "maximum": 250}},
                     ["pattern"], "Regex search with line numbers, bounded input/output and hard worker timeout."),
        }
        return [{"type": "function", "function": {"name": name, "description": description,
                 "parameters": {"type": "object", "properties": properties, "required": required,
                                "additionalProperties": False}}}
                for name, (properties, required, description) in schemas.items()]

    async def execute(self, name: str, args: dict, *, owner: str, chat_flow_id: str) -> dict:
        """The trusted caller must bind owner/flow, never forward model identities."""
        try:
            if not isinstance(args, dict):
                raise FileToolError("invalid_argument", "args must be an object")
            if "owner" in args or "chat_flow_id" in args or "pipeline_key" in args:
                raise FileToolError("untrusted_context", "Identity must be supplied by the trusted caller, not arguments")
            return await asyncio.to_thread(self._execute, name, dict(args), owner, chat_flow_id)
        except FileToolError as exc:
            result = {"ok": False, "code": exc.code, "error": str(exc)}
            if exc.hint:
                result["hint"] = exc.hint
            return result
        except PermissionError as exc:
            return {"ok": False, "code": "permission_denied", "error": str(exc)}
        except UnicodeDecodeError:
            return {"ok": False, "code": "not_utf8", "error": NOT_UTF8_MESSAGE, "hint": NOT_UTF8_HINT}
        except FileNotFoundError:
            return {"ok": False, "code": "not_found", "error": "File/directory does not exist"}
        except (ValueError, OSError) as exc:
            return {"ok": False, "code": "file_error", "error": str(exc)}

    def _execute(self, name: str, args: dict, owner: str, flow: str) -> dict:
        if name not in {"read", "write", "edit", "glob", "grep"}:
            raise FileToolError("unknown_tool", f"Unknown file tool: {name}")
        raw = _string(args, "file_path", args.get("path", "." if name in {"glob", "grep"} else None))
        path = self.sandbox.resolve_agent_path(raw, owner=owner, chat_flow_id=flow, write=name in {"write", "edit"})
        if name in {"glob", "grep"}:
            shared = raw.replace("\\", "/").split("/", 1)[0] if raw.startswith("shared:") else None
            shared_root = self.sandbox.resolve_agent_path(shared, owner=owner, chat_flow_id=flow) if shared else None

            def validate(candidate):
                value = shared + "/" + candidate.relative_to(shared_root).as_posix() if shared else str(candidate)
                return self.sandbox.resolve_agent_path(value, owner=owner, chat_flow_id=flow)

            return self._search(name, args, path, validate, lambda item: self._display_path(item, flow))
        with self.sandbox.file_lock(path):
            # Re-resolve under the lock, so queued operations cannot reuse an old link.
            checked = self.sandbox.resolve_agent_path(raw, owner=owner, chat_flow_id=flow, write=name != "read")
            if checked != path:
                raise FileToolError("stale_version", "Path changed; read again")
            return self._file_operation(name, args, path, owner, flow)

    async def execute_legacy(self, name: str, args: dict, *, owner: str, chat_flow_id: str | None) -> dict:
        """Compatibility only: legacy root/flow path authority is unchanged.

        Do NOT expose this adapter to new agents. Old edit-without-read remains
        available, but is now full-file, locked, atomic and explicitly reported.
        Existing-file write requires a complete prior legacy read.
        """
        def operation():
            raw = _string(args, "file_path", args.get("path", "."))
            resolver = self.sandbox.resolve_path if name in {"write", "edit"} else self.sandbox.resolve_read_path
            path = resolver(raw, chat_flow_id)
            if name in {"glob", "grep"}:
                def validate(candidate):
                    if not self.sandbox.is_path_allowed(candidate) or candidate.is_symlink():
                        raise PermissionError("path not allowed")
                return self._search(name, args, path, validate,
                                    lambda item: self._display_path(item, chat_flow_id or ""))
            with self.sandbox.file_lock(path):
                return self._file_operation(name, args, path, owner, chat_flow_id or "", legacy_edit=True)
        try:
            return await asyncio.to_thread(operation)
        except FileToolError as exc:
            prefix = {"ambiguous_match": "old_string 不唯一：", "no_match": "未找到匹配：",
                      "invalid_pattern": "正则表达式无效："}.get(exc.code, "")
            result = {"ok": False, "code": exc.code, "error": prefix + str(exc)}
            if exc.hint:
                result["hint"] = exc.hint
            return result
        except (OSError, ValueError) as exc:
            return {"ok": False, "code": "file_error", "error": str(exc)}

    def _observation(self, key):
        with self.sandbox._observations_guard:
            return self.sandbox._file_observations.get(key)

    @staticmethod
    def _coverage(previous, version: str | None, start: int, end: int) -> int:
        # Sequential pagination accumulates complete coverage without unbounded intervals.
        covered = previous[1] if previous and previous[0] == version else 0
        if start <= covered:
            covered = max(covered, end)
        return covered

    def _plan_observation(self, key, version, start, end, total):
        covered = self._coverage(self._observation(key), version, start, end)
        return covered, covered >= total

    def _observe(self, key, version: str | None, start: int, end: int, total: int):
        with self.sandbox._observations_guard:
            observations = self.sandbox._file_observations
            covered = self._coverage(observations.get(key), version, start, end)
            observations[key] = (version, covered, covered >= total)
            observations.move_to_end(key)
            while len(observations) > MAX_OBSERVATIONS:
                observations.popitem(last=False)

    def _display_path(self, path: Path, flow: str) -> str:
        """Result paths stay inside the model's addressing scheme.

        Relative to the flow directory when possible (short, no host paths);
        ``shared:``-prefixed for shared resources; absolute for excluded
        workspaces, whose absolute form is the only way to feed it back.
        """
        base = self.sandbox.get_temp_dir(flow) if flow else self.sandbox.root
        for candidate, target in ((base, path),
                                  (Path(os.path.normcase(str(base))), Path(os.path.normcase(str(path))))):
            try:
                return target.relative_to(candidate).as_posix()
            except ValueError:
                continue
        try:
            relative = path.relative_to(self.sandbox.root)
        except ValueError:
            return str(path)
        if relative.parts and relative.parts[0] in SandboxService.SHARED_DIRECTORIES:
            return "shared:" + relative.as_posix()
        return str(path)

    # ── 单文件操作 ────────────────────────────────────────────────

    def _file_operation(self, name: str, args: dict, path: Path, owner: str, flow: str,
                        *, legacy_edit: bool = False) -> dict:
        key = (owner, flow, os.path.normcase(str(path)))
        display = self._display_path(path, flow)
        exists = path.exists()
        if exists and path.is_dir():
            raise FileToolError("is_directory", f"{display} is a directory, not a file",
                                hint="Call glob with this path to list the files inside it.")
        data = self.sandbox.read_complete(path, MAX_FILE_BYTES) if exists else None
        version = self.sandbox.file_version(path, data) if data is not None else None
        if name == "read":
            if data is None:
                # A confirmed absence supersedes an old version, allowing safe
                # recreation after a delete without changing owner identity.
                self._observe(key, None, 0, 0, 0)
                raise FileNotFoundError(path)
            kind = detect_file_type(path)
            if kind["type"] in {"image", "binary"}:
                return self._binary_summary(kind, display)
            text = self._decode_text(data)
            if "\x00" in text:
                return self._binary_summary({**kind, "type": "binary"}, display)
            return self._read_page(args, display, text, len(data), version, key)
        # Decode BEFORE the observation gate: a non-UTF-8 file must report
        # not_utf8 for edit/write as well, instead of sending the model back to
        # a read that can never succeed.
        source = self._decode_text(data) if data is not None else None
        if name == "edit" and data is None:
            raise FileNotFoundError(path)
        observation = self._observation(key)
        expected = args.get("expected_version")
        if expected is not None and (not observation or expected != observation[0]):
            raise FileToolError("stale_version", "expected_version does not match your observation; read again")
        if data is not None:
            if observation is None and not (legacy_edit and name == "edit" and expected is None):
                raise FileToolError("read_required", "Read this existing file before modifying it")
            if observation and observation[0] != version:
                raise FileToolError("stale_version", "File changed since your read; read again")
            if name == "write" and observation and not observation[2]:
                raise FileToolError("incomplete_read", "Only a partial view was read; use edit or read all pages before overwriting")
        elif (observation and observation[0] is not None) or expected is not None:
            raise FileToolError("stale_version", "Previously observed file was removed; read again to confirm absence")
        replacements = 0
        applied: list[tuple[int, int]] = []
        match_modes: set[str] = set()
        diff_omitted = False
        source_eol = _detect_eol(source) if source is not None else "none"
        # Only a file with ONE EOL style is normalized/restored; mixed-EOL files
        # keep byte-exact matching so no whole-file diff is ever produced.
        normalize = source_eol in {"lf", "crlf"}
        if name == "write":
            content = _string(args, "content")
            if normalize:
                content = _restore_eol(_to_lf(content), source_eol)
        else:
            working = _to_lf(source) if normalize else (source or "")
            for spec in self._edit_specs(args):
                working, applied, count, mode, bulk = self._apply_one(
                    working, applied, spec["old_string"], spec["new_string"],
                    spec["replace_all"], normalize, display, source_eol)
                match_modes.add(mode)
                replacements += count
                diff_omitted = diff_omitted or bulk
            content = _restore_eol(working, source_eol) if normalize else working
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            raise FileToolError("file_too_large", f"Maximum file size is {MAX_FILE_BYTES} bytes")
        # Detect non-cooperating external writers before replacement as best effort.
        if data is not None:
            current = self.sandbox.read_complete(path, MAX_FILE_BYTES)
            if self.sandbox.file_version(path, current) != version:
                raise FileToolError("stale_version", "File changed during operation; read again")
        elif path.exists():
            raise FileToolError("stale_version", "File appeared during operation; read first")
        self.sandbox.atomic_write(path, encoded)
        new_version = self.sandbox.file_version(path, encoded)
        # Advance only this owner. Preserve incomplete coverage after partial-read
        # edits: knowing the replacement does not mean knowing unseen file content.
        complete = name == "write" or bool(observation and observation[2])
        self._observe(key, new_version, 0, len(content) if complete else 0, len(content))
        result = {"ok": True, "path": display, "size": len(encoded), "version": new_version,
                  "operation": "create" if data is None else name,
                  "eol": _detect_eol(content), "eol_normalized": source_eol == "crlf"}
        if source_eol in {"mixed", "cr"}:
            result["eol_note"] = ("mixed line endings: matched/kept the on-disk bytes exactly; "
                                  "no EOL normalization or restoration was applied")
        if name == "edit":
            snippet, truncated, changed = ("", False, []) if diff_omitted else _render_changes(content, applied)
            result.update({"replacements": replacements,
                           "match_mode": "+".join(sorted(match_modes)) or "exact",
                           "changed_lines": changed})
            if snippet:
                result["diff"] = snippet
            if truncated or diff_omitted:
                result["diff_truncated"] = True
            if legacy_edit and observation is None:
                result["compatibility_note"] = "Legacy edit performed a complete locked read; use read_file first for stale-version protection."
        if _json_len(result) > self.max_output_bytes:
            # The diff is a convenience; the receipt itself must stay deliverable.
            result.pop("diff", None)
            result["diff_truncated"] = True
        return result

    @staticmethod
    def _decode_text(data: bytes) -> str:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileToolError("not_utf8", NOT_UTF8_MESSAGE, hint=NOT_UTF8_HINT) from exc

    @staticmethod
    def _binary_summary(kind: dict, display: str) -> dict:
        file_type, fmt, size = kind.get("type"), kind.get("format"), kind.get("size", 0)
        if file_type == "image":
            note = (f"这是 {fmt} 图片文件（{size} 字节），内容不会直接以文本/base64 返回。"
                    "请使用 read_image / image_parse 分析图片内容；发送图片请使用 send_file。")
        else:
            note = (f"这是 {fmt or '未知格式'} 二进制文件（{size} 字节），无法以文本读取或编辑。"
                    "发送此文件请使用 send_chat_file；分析内容请用 execute_command。")
        return {"ok": True, "type": file_type, "format": fmt, "size": size, "path": display, "note": note}

    # ── 编辑匹配 ──────────────────────────────────────────────────

    def _edit_specs(self, args: dict) -> list[dict]:
        """Normalize the single-edit and multi-edit argument shapes into one list."""
        edits = args.get("edits")
        if edits is None:
            specs = [{"old_string": args.get("old_string"), "new_string": args.get("new_string"),
                      "replace_all": args.get("replace_all", False)}]
        else:
            if "old_string" in args or "new_string" in args:
                raise FileToolError("invalid_argument", "Pass either old_string/new_string or edits[], not both")
            if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS_PER_CALL:
                raise FileToolError("invalid_argument", f"edits must be a list of 1..{MAX_EDITS_PER_CALL} objects")
            specs = []
            for item in edits:
                if not isinstance(item, dict) or set(item) - {"old_string", "new_string", "replace_all"}:
                    raise FileToolError("invalid_argument", "Each edit accepts only old_string/new_string/replace_all")
                specs.append({"old_string": item.get("old_string"), "new_string": item.get("new_string"),
                              "replace_all": item.get("replace_all", False)})
        for spec in specs:
            old, new, replace_all = spec["old_string"], spec["new_string"], spec["replace_all"]
            if not isinstance(old, str) or not isinstance(new, str) or not old:
                raise FileToolError("invalid_argument", "Nonempty old_string and string new_string required")
            if not isinstance(replace_all, bool):
                raise FileToolError("invalid_argument", "replace_all must be a boolean")
            if old == new:
                raise FileToolError("invalid_argument", "old_string and new_string are identical; nothing to change")
        return specs

    def _apply_one(self, text: str, applied: list[tuple[int, int]], old: str, new: str,
                   replace_all: bool, normalize: bool, display: str, eol: str):
        """Apply one edit. Returns (text, ranges, count, match_mode, bulk)."""
        if normalize:
            old, new = _to_lf(old), _to_lf(new)
        count = text.count(old)
        if count > MAX_RECORDED_REPLACEMENTS and replace_all:
            # Bulk replace_all: one str.replace call and no per-occurrence diff
            # map, which would be unbounded on a large file.
            return text.replace(old, new, -1), applied, count, "exact", True
        spans = self._locate(text, old, new, replace_all, display, eol, count)
        plain = [(start, end, value) for start, end, value, _mode in spans]
        return (_splice(text, plain), _remap_ranges(applied, plain), len(plain), spans[0][3], False)

    def _locate(self, text: str, old: str, new: str, replace_all: bool,
                display: str, eol: str, count: int) -> list[tuple[int, int, str, str]]:
        """Resolve one edit to (start, end, replacement, match_mode) spans."""
        if count:
            if count > 1 and not replace_all:
                positions = self._occurrences(text, old, 5)
                offsets = _line_offsets(text)
                lines = ", ".join(str(_line_of(offsets, position) + 1) for position in positions)
                raise FileToolError(
                    "ambiguous_match",
                    f"old_string occurs {count} times (lines {lines}) in {display}; "
                    "include more surrounding lines to make it unique or set replace_all")
            return [(start, start + len(old), new, "exact")
                    for start in self._occurrences(text, old, None if replace_all else 1)]
        # Exact match failed: degradation levels that never loosen uniqueness.
        for mode, transform in LINE_MATCH_LEVELS:
            spans = self._line_spans(text, old, new, transform)
            if not spans:
                continue
            if len(spans) > MAX_RECORDED_REPLACEMENTS:
                raise FileToolError(
                    "ambiguous_match",
                    f"old_string matches more than {MAX_RECORDED_REPLACEMENTS} lines ignoring whitespace in "
                    f"{display}; include more surrounding lines or edit in smaller chunks")
            if len(spans) > 1 and not replace_all:
                offsets = _line_offsets(text)
                lines = ", ".join(str(_line_of(offsets, start) + 1) for start, _, _ in spans[:5])
                raise FileToolError(
                    "ambiguous_match",
                    f"old_string occurs {len(spans)} times ignoring whitespace (lines {lines}) in {display}; "
                    "include more surrounding lines to make it unique or set replace_all")
            chosen = spans if replace_all else spans[:1]
            return [(start, end, value, mode) for start, end, value in chosen]
        raise self._no_match_error(text, old, display, eol)

    @staticmethod
    def _occurrences(text: str, old: str, limit: int | None) -> list[int]:
        found: list[int] = []
        position = 0
        while limit is None or len(found) < limit:
            start = text.find(old, position)
            if start < 0:
                break
            found.append(start)
            position = start + len(old)
        return found

    @staticmethod
    def _line_spans(text: str, old: str, new: str,
                    transform) -> list[tuple[int, int, str]]:
        old_lines = old.split(_LF)
        if old_lines and old_lines[-1] == "":
            old_lines.pop()
        if not old_lines or not any(line.strip() for line in old_lines):
            return []
        lines = text.split(_LF)
        if len(old_lines) > len(lines):
            return []
        target = [transform(line) for line in old_lines]
        haystack = [transform(line) for line in lines]
        offsets = _line_offsets(text)
        spans: list[tuple[int, int, str]] = []
        for index in range(len(haystack) - len(target) + 1):
            if haystack[index:index + len(target)] != target:
                continue
            start = offsets[index]
            end = offsets[index + len(target)] if index + len(target) < len(offsets) else len(text)
            replaced = text[start:end]
            # Keep the matched lines' own EOL bytes: a tolerant match must never
            # silently rewrite the file's line endings.
            ending = _CRLF if replaced.endswith(_CRLF) else (_LF if replaced.endswith(_LF) else "")
            spans.append((start, end, _line_replacement(new, ending)))
            if len(spans) > MAX_RECORDED_REPLACEMENTS:
                break
        return spans

    @staticmethod
    def _no_match_error(text: str, old: str, display: str, eol: str) -> FileToolError:
        anchor = next((line.strip() for line in old.split(_LF) if line.strip()), "")
        candidates: list[str] = []
        if anchor:
            probe = anchor[:80]
            folded = _normalize_punctuation(probe)
            for number, line in enumerate(text.split(_LF), 1):
                if probe in line or folded in _normalize_punctuation(line):
                    candidates.append(f'{number}: "{line.strip()[:120]}"')
                    if len(candidates) >= 3:
                        break
        message = f"old_string was not found in {display}"
        if candidates:
            message += "; nearest lines: " + ", ".join(candidates)
        style = _EOL_LABELS.get(eol, eol)
        if eol in {"mixed", "cr"}:
            ending = f"the file has {style} line endings, so CR characters must match byte for byte"
        else:
            ending = f"the file has {style} line endings and is shown with LF"
        return FileToolError("no_match", message,
                             hint=f"Check indentation and line endings ({ending}); read the target region and retry with an exact excerpt.")

    # ── 读页 ──────────────────────────────────────────────────────

    def _read_page(self, args, display: str, raw_text: str, size: int,
                   version: str | None, key) -> dict:
        offset = _integer(args, "offset", 1, 1, MAX_FILE_BYTES + 1)
        limit = _integer(args, "limit", 2000, 1, 2000)
        column = _integer(args, "column", 0, 0, MAX_FILE_BYTES)
        text = _to_lf(raw_text)
        lines = text.splitlines(keepends=True)
        if offset > 1 and offset > len(lines):
            raise FileToolError("offset_beyond_eof", f"offset {offset} is past EOF ({len(lines)} lines)",
                                hint="Do not paginate further; the file was already read to the end.")
        if column and (offset > len(lines) or column > len(lines[offset - 1])):
            raise FileToolError("invalid_argument", "column exceeds line length")
        start = sum(map(len, lines[:offset - 1])) + column
        budget = max(256, self.max_output_bytes - READ_METADATA_RESERVE)
        entries: list[tuple[int, int, str]] = []
        remaining = MAX_TEXT_READ_BYTES
        used = 0
        next_offset = next_column = None
        for index in range(offset - 1, min(len(lines), offset - 1 + limit)):
            begin = column if index == offset - 1 else 0
            segment = lines[index][begin:]
            chunk = segment.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
            if not chunk and segment:
                next_offset, next_column = index + 1, begin
                break
            cost = _json_len(chunk)
            if used + cost > budget:
                chunk = _json_prefix(chunk, max(0, budget - used))
                if chunk:
                    entries.append((index, begin, chunk))
                    used += _json_len(chunk)
                next_offset, next_column = index + 1, begin + len(chunk)
                break
            entries.append((index, begin, chunk))
            used += cost
            remaining -= len(chunk.encode("utf-8"))
            if len(chunk) < len(segment):
                next_offset, next_column = index + 1, begin + len(chunk)
                break
            if index + 1 < len(lines):
                next_offset, next_column = index + 2, 0
            else:
                next_offset = next_column = None
        eol = _detect_eol(raw_text)
        eol_normalized = _CR in raw_text
        while True:
            content = "".join(item[2] for item in entries)
            position = start + len(content)
            _, complete = self._plan_observation(key, version, start, position, len(text))
            result = {"ok": True, "path": display, "version": version, "size": size,
                      "offset": offset, "column": column, "content": content,
                      "totalLines": len(lines), "truncated": position < len(text),
                      "next_offset": next_offset, "next_column": next_column,
                      "eol": eol, "eol_normalized": eol_normalized,
                      "complete_observation": complete}
            if eol in {"mixed", "cr"}:
                result["eol_note"] = ("mixed line endings: display is LF-normalized but edits must match "
                                      "the on-disk bytes exactly")
            if _json_len(result) <= self.max_output_bytes:
                break
            if not entries:
                raise FileToolError("output_limit",
                                    f"Read result cannot fit into {self.max_output_bytes} bytes",
                                    hint="Raise agent.tools.max_output_bytes or read a smaller file.")
            index, begin, _chunk = entries.pop()
            next_offset, next_column = index + 1, begin
        # Register only after the page is deliverable: a model that never sees
        # the content must not hold a "read" claim on it.
        self._observe(key, version, start, position, len(text))
        return result

    # ── 搜索 ──────────────────────────────────────────────────────

    @staticmethod
    def _load_gitignore(base: Path) -> list[tuple[str, bool]]:
        """Shallow root-level .gitignore parse (no nesting, no negations)."""
        try:
            raw_text = (base / ".gitignore").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        rules: list[tuple[str, bool]] = []
        for raw in raw_text.splitlines()[:MAX_GITIGNORE_RULES]:
            line = raw.strip()
            if not line or line.startswith(("#", "!")):
                continue
            dir_only = line.endswith("/")
            pattern = line.strip("/").replace("**/", "")
            if not pattern or "**" in pattern:
                continue
            rules.append((pattern, dir_only))
        return rules

    def _skip_entry(self, entry, base: Path, gitignore: list[tuple[str, bool]]) -> bool:
        if entry.name in self.ignored_directories or entry.name.startswith(".neobot-write-"):
            return True
        if not gitignore:
            return False
        try:
            relative = Path(entry.path).relative_to(base).as_posix()
            is_dir = entry.is_dir()
        except (OSError, ValueError):
            return False
        for pattern, dir_only in gitignore:
            if dir_only and not is_dir:
                continue
            if fnmatch.fnmatchcase(entry.name, pattern):
                return True
            if ("/" in pattern or "*" in pattern) and fnmatch.fnmatchcase(relative, pattern):
                return True
            if relative == pattern or relative.startswith(pattern + "/"):
                return True
        return False

    def _search(self, name: str, args: dict, base: Path, validate, display) -> dict:
        limit = _integer(args, "limit", 100 if name == "glob" else 250, 1, 100 if name == "glob" else 250)
        pattern = _string(args, "pattern")
        if not pattern or len(pattern) > 512:
            raise FileToolError("invalid_pattern", "pattern must have 1..512 characters")
        include = _pattern(pattern if name == "glob" else _string(args, "include", "*"))
        if not base.exists():
            raise FileNotFoundError(base)
        gitignore = self._load_gitignore(base)
        deadline = time.monotonic() + MAX_SEARCH_SECONDS
        stack = [base]
        candidates = []
        visited = 0
        reasons = set()
        while stack:
            current = stack.pop()
            if time.monotonic() > deadline or visited >= MAX_SCAN_ENTRIES or len(candidates) >= MAX_SCAN_FILES:
                reasons.add("scan_limit")
                break
            try:
                validate(current)
                if current.is_file():
                    relative = current.relative_to(base).as_posix() if current != base else current.name
                    if _matches(relative, include):
                        candidates.append((current.stat().st_mtime_ns, current, relative))
                elif current.is_dir():
                    with os.scandir(current) as entries:
                        for entry in entries:
                            visited += 1
                            if visited >= MAX_SCAN_ENTRIES or time.monotonic() > deadline:
                                reasons.add("scan_limit")
                                break
                            if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
                                continue
                            if self._skip_entry(entry, base, gitignore):
                                continue
                            stack.append(Path(entry.path))
            except (OSError, ValueError):
                reasons.add("skipped_unreadable")
        candidates.sort(key=lambda item: (-item[0], str(item[1])))
        if name == "glob":
            if len(candidates) > limit:
                reasons.add("result_limit")
            paths = [display(item[1]) for item in candidates[:limit]]
            return {"ok": True, "root": display(base), "paths": paths, "count": len(paths),
                    "truncated": bool(reasons), "truncation_reasons": sorted(reasons),
                    "scanned_entries": visited, "total_is_exact": not reasons}
        files, total_bytes = [], 0
        for _, path, _ in candidates:
            if time.monotonic() > deadline:
                reasons.add("scan_limit")
                break
            try:
                validate(path)
                with self.sandbox.file_lock(path):
                    data = self.sandbox.read_complete(path, min(MAX_FILE_BYTES, MAX_SEARCH_BYTES - total_bytes))
                total_bytes += len(data)
                text = data.decode("utf-8")
                if "\x00" not in text:
                    files.append((display(path), text))
            except UnicodeDecodeError:
                continue
            except ValueError:
                reasons.add("byte_limit")
            except OSError:
                reasons.add("skipped_unreadable")
        request = {"pattern": pattern, "ignore_case": bool(args.get("ignore_case", False)), "files": files, "limit": limit}
        try:
            process = subprocess.run([sys.executable, "-I", "-c", _REGEX_WORKER],
                                     input=json.dumps(request).encode("utf-8"), capture_output=True,
                                     timeout=REGEX_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired:
            raise FileToolError("search_timeout", "Regex worker exceeded hard time limit; simplify pattern") from None
        if process.returncode:
            raise FileToolError("search_failed", "Isolated regex worker failed")
        result = json.loads(process.stdout)
        if "error" in result:
            raise FileToolError("invalid_pattern", result["error"])
        if result["truncated"]:
            reasons.add("result_limit")
        return {"ok": True, "root": display(base), "matches": result["matches"],
                "truncated": bool(reasons), "truncation_reasons": sorted(reasons),
                "files_searched": len(files), "bytes_searched": total_bytes,
                "total_is_exact": not reasons, "backend": "isolated_python_regex"}
