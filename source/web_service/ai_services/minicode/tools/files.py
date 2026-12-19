"""File tools over the VM: read, write, edit, glob, grep.

Pequeroku adaptation: instead of the local filesystem, everything is done against
the user's VM via ``VMServiceClient`` (read_file / upload_files / list_dirs /
search). The ``edit`` matching-strategy cascade (exact → flexible → block-anchor)
is kept verbatim from minicode: it is pure and very valuable for getting the
model's ``oldString`` to match even when it doesn't copy the exact whitespace.
"""

from __future__ import annotations

import difflib
import fnmatch
import posixpath
import re

from vm_manager.vm_client import SearchRequest, VMPaths
from ..storage import publish, upload

from .base import Tool, ToolContext, truncate
from . import vm

DEFAULT_READ_LIMIT = 2000
MAX_LINE_CHARS = 2000
GLOB_DEEP_DEPTH = 12
GLOB_SHALLOW_DEPTH = 4


# --------------------------------------------------------------------------- #
# VM helpers
# --------------------------------------------------------------------------- #
def _read_file(client, cid: str, path: str) -> dict:
    """The VM's ``read_file`` → dict {name, content, length, found}."""
    resp = client.read_file(cid, path)
    return resp if isinstance(resp, dict) else {}


def _write_file(client, cid: str, path: str, content: str) -> None:
    """Write (create/overwrite) a text file on the VM."""
    upload(client, cid, path, content)


def _list_dir(client, cid: str, path: str, depth: int = 1) -> list[dict]:
    resp = client.list_dirs(cid, VMPaths(paths=[path], depth=depth))
    return [e for e in resp if isinstance(e, dict)] if isinstance(resp, list) else []


def _similar(client, cid: str, path: str) -> list[str]:
    parent = posixpath.dirname(path) or "/"
    name = posixpath.basename(path)
    try:
        entries = _list_dir(client, cid, parent, depth=1)
        names = [e.get("name", "") for e in entries]
        return difflib.get_close_matches(name, names, n=3)
    except Exception:
        return []


def _mini_diff(old: str, new: str) -> str:
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1)
    lines = list(diff)[2:]  # strip the ---/+++ headers
    return "\n".join(lines[:40])


# --------------------------------------------------------------------------- #
# edit: matching-strategy cascade (unchanged from minicode)
# --------------------------------------------------------------------------- #
class EditError(Exception):
    pass


def _exact(content: str, old: str) -> list[tuple[int, int]]:
    out, start = [], content.find(old)
    while start != -1:
        out.append((start, start + len(old)))
        start = content.find(old, start + 1)
    return out


def _flexible(content: str, old: str) -> list[tuple[int, int]]:
    """Tolerates whitespace/indentation differences: each run of spaces in ``old``
    becomes ``\\s+`` and the rest is escaped."""
    parts = [p for p in re.split(r"(\s+)", old) if p != ""]
    if not parts:
        return []
    pattern = "".join(r"\s+" if p.isspace() else re.escape(p) for p in parts)
    try:
        return [(m.start(), m.end()) for m in re.finditer(pattern, content)]
    except re.error:
        return []


def _block_anchor(content: str, old: str) -> list[tuple[int, int]]:
    """Last resort: anchor the block's first and last line (>=3 lines)."""
    old_lines = old.split("\n")
    if len(old_lines) < 3:
        return []
    first = old_lines[0].strip()
    last = next((l.strip() for l in reversed(old_lines) if l.strip()), "")
    if not first or not last:
        return []
    # Walk backwards so every first line sees the closest following end.
    # Repeated start markers with no end used to rescan the entire suffix.
    end: int | None = None
    offset = len(content) + 1
    matches = []
    for line in reversed(content.split("\n")):
        offset -= len(line) + 1
        stripped = line.strip()
        if stripped == first and end is not None:
            matches.append((offset, end))
        if stripped == last:
            end = offset + len(line)
    return matches[::-1]


def apply_edit(content: str, old: str, new: str, replace_all: bool = False) -> str:
    if not old:
        raise EditError("oldString must not be empty for replacement.")
    if replace_all and old in content:
        return content.replace(old, new)
    for strategy in (_exact, _flexible, _block_anchor):
        matches = strategy(content, old)
        if not matches:
            continue
        if replace_all:
            parts = []
            last = 0
            for start, end in matches:
                if start < last:
                    raise EditError("Overlapping blocks. Provide more context.")
                parts.extend((content[last:start], new))
                last = end
            parts.append(content[last:])
            return "".join(parts)
        if len(matches) > 1:
            raise EditError(
                f"oldString appears {len(matches)} times; add more surrounding "
                "context to make it unique (or use replaceAll)."
            )
        s, e = matches[0]
        return content[:s] + new + content[e:]
    raise EditError(
        "oldString was not found in the file; it must match the file content "
        "(whitespace differences are tolerated)."
    )


# --------------------------------------------------------------------------- #
# tools
# --------------------------------------------------------------------------- #
class ReadTool(Tool):
    name = "read"
    read_only = True
    description = (
        "Read a file from the VM workspace. Returns numbered lines. Use offset/limit "
        "to paginate large files. Detects directories, binaries and missing files."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filePath": {
                "type": "string",
                "description": "Path to the file (absolute or relative to /app).",
            },
            "offset": {
                "type": "integer",
                "description": "1-indexed line to start from.",
            },
            "limit": {
                "type": "integer",
                "description": "Max lines to read (default 2000).",
            },
        },
        "required": ["filePath"],
    }

    def execute(self, args: dict, ctx: ToolContext) -> str:
        client, cid = vm.get_client(ctx)
        path = vm.resolve(ctx, args["filePath"])
        resp = _read_file(client, cid, path)

        if not resp.get("found"):
            # It may be a directory or not exist: we try to list it.
            entries = _list_dir(client, cid, path, depth=1)
            real = [e for e in entries if e.get("path") != path]
            if real:
                vm.audit("read_file", cid, "List directory", {"path": path})
                names = sorted(
                    e.get("name", "")
                    + ("/" if e.get("path_type") == "directory" else "")
                    for e in real
                )
                return f"Directory {path}:\n" + "\n".join(names[:200])
            sims = _similar(client, cid, path)
            hint = f" Did you mean: {', '.join(sims)}?" if sims else ""
            vm.audit(
                "read_file", cid, "Read file (missing)", {"path": path}, success=False
            )
            return f"Error: file {path} does not exist.{hint}"

        content = resp.get("content") or ""
        if "\x00" in content[:1024]:
            return f"Error: binary file, cannot read as text: {path}"

        offset = max(int(args.get("offset", 1) or 1), 1)
        limit = max(1, int(args.get("limit", DEFAULT_READ_LIMIT) or DEFAULT_READ_LIMIT))
        lines = content.split("\n")
        chunk = lines[offset - 1 : offset - 1 + limit]
        out: list[str] = []
        for i, line in enumerate(chunk, start=offset):
            if len(line) > MAX_LINE_CHARS:
                line = line[:MAX_LINE_CHARS] + "… (line truncated)"
            out.append(f"{i:>6}\t{line}")
        result = "\n".join(out)
        if offset - 1 + limit < len(lines):
            result += f"\n\n[the file has {len(lines)} lines; continue with offset={offset + limit}]"
        vm.audit("read_file", cid, "Read file", {"path": path})
        return result or "(empty file)"


class WriteTool(Tool):
    name = "write"
    description = (
        "Write content to a file in the VM, creating it (and any parent directories) "
        "or overwriting it completely. Use `edit` for small targeted changes instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filePath": {"type": "string", "description": "Path to the file."},
            "content": {"type": "string", "description": "Full file content."},
        },
        "required": ["filePath", "content"],
    }

    def execute(self, args: dict, ctx: ToolContext) -> str:
        client, cid = vm.get_client(ctx)
        path = vm.resolve(ctx, args["filePath"])
        content = args["content"]
        _write_file(client, cid, path, content)
        vm.audit("create_file", cid, "File created", {"path": path})
        n = len(content.splitlines())
        return f"Wrote {path} ({n} lines)."


class EditTool(Tool):
    name = "edit"
    description = (
        "Replace oldString with newString in a file in the VM. oldString must match "
        "the file (whitespace differences are tolerated) and be unique unless "
        "replaceAll is true. If oldString is empty, the file is created with newString."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filePath": {"type": "string", "description": "File to modify."},
            "oldString": {
                "type": "string",
                "description": "Text to replace (empty = create file).",
            },
            "newString": {
                "type": "string",
                "description": "Replacement text (must differ from oldString).",
            },
            "replaceAll": {
                "type": "boolean",
                "description": "Replace all occurrences.",
            },
        },
        "required": ["filePath", "oldString", "newString"],
    }

    def execute(self, args: dict, ctx: ToolContext) -> str:
        client, cid = vm.get_client(ctx)
        path = vm.resolve(ctx, args["filePath"])
        old = args.get("oldString", "")
        new = args["newString"]
        if (
            not isinstance(old, str)
            or not isinstance(new, str)
            or not isinstance(args.get("replaceAll", False), bool)
        ):
            return "Error: edit requires strings and a boolean replaceAll."
        if old == new:
            return "Error: oldString and newString are identical."
        if old == "":
            if _read_file(client, cid, path).get("found") is not False:
                return "Error: cannot create over an existing or unreadable file. Use write for explicit replacement."
            publish(client, cid, path, new, None)
            vm.audit("create_file", cid, "File created (edit)", {"path": path})
            return f"Created {path}."

        resp = _read_file(client, cid, path)
        if not resp.get("found"):
            return f"Error: file {path} does not exist."
        content = resp.get("content") or ""
        try:
            updated = apply_edit(content, old, new, bool(args.get("replaceAll")))
        except EditError as e:
            return f"Error: {e}"
        _write_file(client, cid, path, updated)
        vm.audit("create_file", cid, "File edited", {"path": path})
        diff = _mini_diff(content, updated)
        return f"Edited {path}.\n{diff}" if diff else f"Edited {path}."


class GlobTool(Tool):
    name = "glob"
    read_only = True
    description = (
        "Find files matching a glob pattern (e.g. src/**/*.py) in the VM. Returns up "
        "to 100 paths. Use grep to search file contents instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern."},
            "path": {
                "type": "string",
                "description": "Root directory (default: /app).",
            },
        },
        "required": ["pattern"],
    }

    def execute(self, args: dict, ctx: ToolContext) -> str:
        client, cid = vm.get_client(ctx)
        pattern = args["pattern"]
        root = vm.resolve(ctx, args.get("path") or ctx.config.workdir)
        depth = GLOB_DEEP_DEPTH if "**" in pattern else GLOB_SHALLOW_DEPTH
        entries = _list_dir(client, cid, root, depth=depth)

        matches: list[str] = []
        for e in entries:
            if e.get("path_type") != "file":
                continue
            p = e.get("path", "")
            target = vm.relpath(p, root) if "/" in pattern else e.get("name", "")
            if fnmatch.fnmatch(target, pattern):
                matches.append(p)
        matches.sort()
        if not matches:
            return "No files found."
        vm.audit("read_workspace", cid, "Glob", {"pattern": pattern, "root": root})
        shown = matches[:100]
        out = "\n".join(shown)
        if len(matches) > 100:
            out += f"\n\n[showing 100 of {len(matches)}; use a more specific pattern]"
        return out


class GrepTool(Tool):
    name = "grep"
    read_only = True
    description = (
        "Search file contents in the VM with a text/regex pattern (grep). Returns "
        "matches as path: line. Optionally filter files with an include glob (e.g. *.py)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Text or regex pattern."},
            "path": {
                "type": "string",
                "description": "Directory to search (default: /app).",
            },
            "include": {
                "type": "string",
                "description": "Glob filter for files (e.g. *.py).",
            },
        },
        "required": ["pattern"],
    }

    def execute(self, args: dict, ctx: ToolContext) -> str:
        client, cid = vm.get_client(ctx)
        pattern = args["pattern"]
        root = vm.resolve(ctx, args.get("path") or ctx.config.workdir)
        include = args.get("include")
        req = SearchRequest(
            pattern=pattern,
            root=root,
            case_insensitive=False,
            include_globs=[include] if include else [],
            max_results_total=250,
            timeout_seconds=10,
        ).apply_exclude_diff()
        resp = client.search(cid, req)
        hits = resp if isinstance(resp, list) else []

        lines: list[str] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            path = hit.get("path", "")
            for m in hit.get("matchs", []) or []:
                lines.append(f"{path}: {str(m)[:200]}")
        vm.audit("search", cid, "Grep", {"pattern": pattern, "root": root})
        return truncate("\n".join(lines)) if lines else "No matches."
