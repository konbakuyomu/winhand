"""File tools modelled on what coding agents need: numbered reads, exact edits,
fast search, finding and managing files. Handles UTF-8/UTF-8-BOM/GBK files, keeps
CRLF files CRLF and copes with long, spaced and CJK paths on Windows."""

from __future__ import annotations

import ast
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import winenv
from .session.text import width

_ENCODINGS = ("utf-8", "gb18030")
MAX_LINE = 2000
# How much one tool result holds, counted as width() (UTF-8 size: a Chinese character counts 3).
# Clients cap results in tokens (Claude Code at 25k by default); 60,000 characters of Chinese or
# dense code went over it, and the whole result was lost.
OUTPUT_BUDGET = 40_000
READ_MAX_CHARS = OUTPUT_BUDGET
SEARCH_BUDGET_S = 35.0  # answer before the client's ~60 s limit, with what was found so far
FIND_BUDGET_S = 35.0
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "$Recycle.Bin", "System Volume Information"}


class FsError(RuntimeError):
    pass


def _p(path: str) -> str:
    if not path:
        raise FsError("path is empty")
    return winenv.long_path(path)


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace"), "utf-16"
    for enc in _ENCODINGS:
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1"


def _is_binary(data: bytes) -> bool:
    head = data[:8192]
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in head


def _read_bytes(path: str) -> bytes:
    full = _p(path)
    if not os.path.exists(full):
        raise FsError(f"no such file: {path}")
    if os.path.isdir(full):
        raise FsError(f"{path} is a directory; use fs_list")
    # Share read, write and delete so other programs can replace a file while it is being read
    with open(full, "rb") as fh:
        return fh.read()


def _read_text_bytes(path: str, encoding: str | None = None) -> tuple[str, str, bytes]:
    data = _read_bytes(path)
    if encoding:
        try:
            return data.decode(encoding, errors="replace"), encoding, data
        except LookupError:
            raise FsError(f"unknown encoding {encoding!r} (e.g. utf-8, gbk, utf-16, latin-1)") from None
    if _is_binary(data):
        raise FsError(f"{path} looks binary ({len(data)} bytes); not shown as text")
    text, found = _decode(data)
    return text, found, data


def read_text(path: str) -> tuple[str, str]:
    text, encoding, _ = _read_text_bytes(path)
    return text, encoding


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(_p(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_expected(path: str, expected: str | None) -> None:
    """Optimistic locking: refuse to write when the file is not what the caller last saw.
    Nothing, or an empty value (what a model sends for "not given"), means no check: "the file
    must not exist" is fs_write(overwrite=False), which needs no empty value to say."""
    if not expected or not expected.strip():
        return
    full = _p(path)
    current = sha256_of(path) if os.path.isfile(full) else ""
    if current != expected.strip().lower():
        state = f"its sha256 is now {current[:12]}…" if current else "it does not exist"
        raise FsError(f"{path} changed since you read it ({state}); read it again before writing")


# ------------------------------------------------------------------ writing


def _replace_file_windows(target: str, replacement: str) -> bool:
    """ReplaceFileW keeps the target's ACL, attributes and creation time (os.replace does not)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ReplaceFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    kernel32.ReplaceFileW.restype = wintypes.BOOL
    return bool(kernel32.ReplaceFileW(target, replacement, None, 0x2, None, None))  # IGNORE_MERGE_ERRORS


def replace_with(temp: str, full: str) -> None:
    """Move `temp` over `full`; on Windows the existing file's ACL and attributes are kept."""
    if winenv.IS_WINDOWS and os.path.isfile(full) and _replace_file_windows(full, temp):
        return
    if not winenv.IS_WINDOWS and os.path.isfile(full):
        shutil.copymode(full, temp)
    os.replace(temp, full)


def write_bytes_atomic(path: str, data: bytes, create_dirs: bool = True) -> str | None:
    """Write via a temporary file and a rename, so a crash never leaves half a file.
    Falls back to writing in place when another program holds the file open.
    Returns a note when it had to fall back."""
    full = _p(path)
    directory = os.path.dirname(full) or "."
    if create_dirs:
        os.makedirs(directory, exist_ok=True)
    if os.path.islink(full):  # write through the link, as before, instead of replacing it
        with open(full, "wb") as fh:
            fh.write(data)
        return None
    temp = os.path.join(directory, f".{os.path.basename(full)}.winhand-{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(temp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        with open(full, "wb") as fh:  # e.g. no right to create files in the folder
            fh.write(data)
        return "written in place (could not create a temporary file next to it)"
    try:
        replace_with(temp, full)
        return None
    except OSError:
        with open(full, "wb") as fh:
            fh.write(data)
        return "written in place (the file is held open by another program)"
    finally:
        try:
            os.remove(temp)
        except OSError:
            pass


def _encode_text(text: str, encoding: str) -> tuple[bytes, str]:
    write_enc = "utf-8" if encoding == "latin-1" else encoding
    if write_enc == "utf-8-sig":
        return b"\xef\xbb\xbf" + text.encode("utf-8"), write_enc
    return text.encode(write_enc), write_enc


def write_text_like(path: str, text: str, encoding: str) -> tuple[str, str | None]:
    """Write text back in the file's own encoding. Returns (encoding, note)."""
    data, write_enc = _encode_text(text, encoding)
    return write_enc, write_bytes_atomic(path, data, create_dirs=False)


# ------------------------------------------------------------------ reading and editing


def _numbered(
    lines: list[str], start: int, digits: int, room: int | None, at_least_one: bool
) -> tuple[list[str], int]:
    """`lines` numbered from `start` (`  12\\ttext`), very long ones cut, as many as fit in `room`
    characters (None: all). Returns the entries and the characters they take."""
    body: list[str] = []
    used = 0
    for i, line in enumerate(lines, start):
        if len(line) > MAX_LINE:
            line = line[:MAX_LINE] + f"…[{len(line) - MAX_LINE} chars truncated]"
        entry = f"{i:>{digits}}\t{line}"
        size = width(entry) + 1
        if (body or not at_least_one) and room is not None and used + size > room:
            break
        body.append(entry)
        used += size
    return body, used


def _read_facts(path: str, text: str, encoding: str, data: bytes, total: int) -> dict:
    return {
        "path": path,
        "encoding": encoding,
        "total_lines": total,
        "newline": "crlf" if "\r\n" in text else "lf",
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def fs_read(
    path: str,
    offset: int = 1,
    limit: int = 2000,
    tail: int | None = None,
    max_chars: int = READ_MAX_CHARS,
    encoding: str | None = None,
) -> dict:
    text, encoding, data = _read_text_bytes(path, encoding)
    lines = text.splitlines()
    total = len(lines)
    if tail:
        start = max(1, total - tail + 1)
        count = tail
    else:
        start = max(1, offset)
        count = max(1, limit)
    chosen = lines[start - 1 : start - 1 + count]
    digits = len(str(start + len(chosen)))
    body, _ = _numbered(chosen, start, digits, max_chars or None, at_least_one=True)
    out = _read_facts(path, text, encoding, data, total)
    out["content"] = "\n".join(body)
    end = start - 1 + len(body)
    if end < total:
        why = f" (stopped at max_chars={max_chars})" if len(body) < len(chosen) else ""
        out["more"] = f"lines {end + 1}-{total} not shown{why}: fs_read(path, offset={end + 1})"
    return out


RANGES_MAX = 20
RANGE_GAP = "--"  # between two ranges, as fs_search and ripgrep separate context groups


def _merged_ranges(ranges: list) -> list[tuple[int, int]]:
    """[[start, end], ...] checked, sorted, and overlapping or touching ranges joined."""
    if not ranges:
        raise FsError("ranges is empty: give [[start, end], ...]")
    if len(ranges) > RANGES_MAX:
        raise FsError(f"at most {RANGES_MAX} ranges in one read, got {len(ranges)}")
    spans = []
    for n, r in enumerate(ranges, 1):
        if (
            not isinstance(r, (list, tuple))
            or len(r) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) for x in r)
        ):
            raise FsError(f"range {n} must be [start, end] with two whole numbers, got {r!r}")
        start, end = r
        if start < 1 or end < start:
            raise FsError(f"range {n} [{start}, {end}]: lines count from 1 and end must not be before start")
        spans.append((start, end))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def fs_read_ranges(
    path: str, ranges: list, max_chars: int = READ_MAX_CHARS, encoding: str | None = None
) -> dict:
    """Several line ranges of one text file from one read: numbered as in the file, `--` between
    ranges, one sha256, max_chars shared. Ranges are 1-based with the end included; overlapping
    ones are joined, ends past the file are cut, starts past it are listed in `note`."""
    spans = _merged_ranges(ranges)
    text, encoding, data = _read_text_bytes(path, encoding)
    lines = text.splitlines()
    total = len(lines)
    past = [[s, e] for s, e in spans if s > total]
    spans = [(s, min(e, total)) for s, e in spans if s <= total]
    digits = len(str(spans[-1][1])) if spans else 1
    room = max_chars or None
    body: list[str] = []
    shown: list[list[int]] = []
    left: list[list[int]] = []
    used = 0
    for start, end in spans:
        if left:
            left.append([start, end])
            continue
        gap = len(RANGE_GAP) + 1 if body else 0
        part, size = _numbered(
            lines[start - 1 : end],
            start,
            digits,
            None if room is None else max(0, room - used - gap),
            at_least_one=not body,
        )
        if part:
            if body:
                body.append(RANGE_GAP)
            body.extend(part)
            used += size + gap
            shown.append([start, start + len(part) - 1])
        if start + len(part) - 1 < end:
            left.append([start + len(part), end])
    out = _read_facts(path, text, encoding, data, total)
    out["content"] = "\n".join(body)
    out["ranges"] = shown
    if left:
        out["more"] = f"stopped at max_chars={max_chars}; not shown yet: fs_read(path, ranges={left})"
    if past:
        out["note"] = f"{'range' if len(past) == 1 else 'ranges'} {past} start past the end ({total} lines)"
    return out


# ------------------------------------------------------------------ outlines

OUTLINE_MARKDOWN = (".md", ".markdown")
OUTLINE_PYTHON = (".py", ".pyw")
OUTLINE_TITLE_MAX = 120
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_PY_DEF = re.compile(r"^([ \t]*)(async[ \t]+def|def|class)[ \t]+([A-Za-z_]\w*)")


def _markdown_outline(lines: list[str]) -> list[tuple[int, int | None, int, str]]:
    """ATX headings (# to ######) as (start, end, depth, label); a section ends before the next
    heading of the same or a higher level. Fenced code (``` and ~~~) and a leading YAML front
    matter are skipped: their # lines are comments, not headings."""
    found: list[tuple[int, int, str]] = []
    i = 0
    if lines and lines[0].strip() == "---":
        for j in range(1, len(lines)):
            if lines[j].strip() in ("---", "..."):
                i = j + 1
                break
    fence: str | None = None
    for n in range(i, len(lines)):
        line = lines[n]
        m = _FENCE.match(line)
        if fence:
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= len(fence)
                and not line[m.end() :].strip()
            ):
                fence = None
            continue
        if m:
            fence = m.group(1)
            continue
        h = _ATX.match(line)
        if not h:
            continue
        title = re.sub(r"(?:^|[ \t]+)#+$", "", h.group(2) or "").strip()
        if title:
            found.append((n + 1, len(h.group(1)), title[:OUTLINE_TITLE_MAX]))
    out = []
    for k, (start, level, title) in enumerate(found):
        end = len(lines)
        for later, later_level, _ in found[k + 1 :]:
            if later_level <= level:
                end = later - 1
                break
        out.append((start, end, level - 1, f"{'#' * level} {title}"))
    return out


def _python_outline(text: str) -> tuple[list[tuple[int, int | None, int, str]], str | None]:
    """Top-level classes and functions and the methods (and classes) inside classes, as (start,
    end, depth, label); a definition starts at its first decorator. A file Python cannot parse
    falls back to matching def/class lines, without ends."""

    def label(node) -> str:
        kind = {"ClassDef": "class", "FunctionDef": "def", "AsyncFunctionDef": "async def"}[
            type(node).__name__
        ]
        return f"{kind} {node.name}"

    def start(node) -> int:
        return min([node.lineno, *(d.lineno for d in node.decorator_list)])

    defs = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    try:
        tree = ast.parse(text.lstrip("﻿"))
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        out = []
        for n, line in enumerate(text.splitlines(), 1):
            m = _PY_DEF.match(line)
            if m:
                out.append((n, None, 1 if m.group(1) else 0, f"{' '.join(m.group(2).split())} {m.group(3)}"))
        where = f" at line {exc.lineno}" if isinstance(exc, SyntaxError) and exc.lineno else ""
        return (
            out,
            f"Python could not parse the file{where} ({type(exc).__name__}); def/class lines only, without ends",
        )
    out = []
    for node in tree.body:
        if not isinstance(node, defs):
            continue
        out.append((start(node), node.end_lineno, 0, label(node)))
        if isinstance(node, ast.ClassDef):
            out.extend(
                (start(sub), sub.end_lineno, 1, label(sub)) for sub in node.body if isinstance(sub, defs)
            )
    return out, None


def fs_outline(path: str, max_chars: int = READ_MAX_CHARS, encoding: str | None = None) -> dict:
    """The file's outline instead of its lines: `12-40 ## Setup` for Markdown headings,
    `88-140 class Foo` and `95-120   def bar` for Python. Read a part with fs_read(path,
    ranges=[[12, 40]]). Past max_chars the deepest levels are left out first."""
    text, encoding, data = _read_text_bytes(path, encoding)
    lines = text.splitlines()
    out = _read_facts(path, text, encoding, data, len(lines))
    ext = os.path.splitext(path)[1].lower()
    note = None
    if ext in OUTLINE_MARKDOWN:
        entries = _markdown_outline(lines)
    elif ext in OUTLINE_PYTHON:
        entries, note = _python_outline(text)
    else:
        out["outline"] = []
        out["note"] = (
            "outline knows Markdown (.md) and Python (.py); for other files search for the "
            "definitions with fs_search, then read them with ranges"
        )
        return out

    def render(e: tuple[int, int | None, int, str]) -> str:
        start, end, depth, label = e
        indent = "  " * depth if ext in OUTLINE_PYTHON else ""  # Markdown shows its level in the #s
        return f"{start}-{end} {indent}{label}" if end is not None else f"{start} {indent}{label}"

    room = (max_chars or OUTPUT_BUDGET) - 400  # the other fields and the notes
    rendered = [render(e) for e in entries]
    cost = sum(width(r) + 4 for r in rendered)  # quotes, comma and space in the JSON list
    dropped = 0
    while cost > room and entries and max(e[2] for e in entries) > 0:
        deepest = max(e[2] for e in entries)
        keep = [(e, r) for e, r in zip(entries, rendered, strict=True) if e[2] < deepest]
        dropped += len(entries) - len(keep)
        entries, rendered = [e for e, _ in keep], [r for _, r in keep]
        cost = sum(width(r) + 4 for r in rendered)
    notes = [note] if note else []
    if dropped:
        notes.append(
            f"{dropped} deeper entries left out to fit max_chars; read a section with ranges to see what is in it"
        )
    if cost > room:
        kept, used = [], 0
        for r in rendered:
            if used + width(r) + 4 > room:
                break
            kept.append(r)
            used += width(r) + 4
        notes.append(
            f"the first {len(kept)} of {len(rendered)} entries; read on with ranges from line {entries[len(kept)][0]}"
        )
        rendered = kept
    out["outline"] = rendered
    if notes:
        out["note"] = "; ".join(notes)
    return out


APPEND_PEEK_BYTES = 65_536


def fs_write(
    path: str,
    content: str,
    encoding: str = "utf-8",
    create_dirs: bool = True,
    append: bool = False,
    expected_sha256: str | None = None,
    overwrite: bool = True,
) -> dict:
    from .redact import refuse_placeholders

    refuse_placeholders(content)
    full = _p(path)
    if not overwrite and os.path.exists(full):
        raise FsError(f"{path} already exists; overwrite=false only creates a file that is not there yet")
    _check_expected(path, expected_sha256)
    note = None
    newline = None
    if append:
        if create_dirs:
            os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
        if os.path.isfile(full):
            with open(full, "rb") as fh:  # the line ending from the file's end: a big log is not read whole
                start = max(0, os.path.getsize(full) - APPEND_PEEK_BYTES)
                fh.seek(start)
                tail = fh.read()[1 if start else 0 :]  # a cut may land between \r and \n
            crlf = b"\r\n" in tail
            lf = b"\n" in tail.replace(b"\r\n", b"")
            if crlf != lf:
                normalized = content.replace("\r\n", "\n")
                if crlf:
                    normalized = normalized.replace("\n", "\r\n")
                if normalized != content:
                    content = normalized
                    newline = "crlf" if crlf else "lf"
        enc = "utf-8" if encoding == "utf-8-sig" and os.path.isfile(full) else encoding
        data = content.encode(enc, errors="strict")
        with open(full, "ab") as fh:
            fh.write(data)
    else:
        data = content.encode(encoding, errors="strict")
        note = write_bytes_atomic(path, data, create_dirs)
    out = {"path": path, "bytes": len(data), "encoding": encoding, "sha256": sha256_of(path)}
    if append:
        out["size"] = os.path.getsize(full)
    if newline:
        out["newline"] = newline
    if note:
        out["note"] = note
    return out


CLOSEST_MAX_LINES = 20_000  # files longer than this are not searched for a near match


def _closest(text: str, old: str) -> str:
    """The part of the file most like `old`, with its lines and a diff, so the next try can copy the
    real text instead of guessing again (the way DesktopCommander's edit_block answers a miss)."""
    want = old.replace("\r\n", "\n").strip("\n")
    lines = text.replace("\r\n", "\n").split("\n")
    size = len(want.split("\n"))
    if not want.strip() or len(lines) > CLOSEST_MAX_LINES:
        return ""
    best, at = 0.0, -1
    matcher = difflib.SequenceMatcher(None, "", want, autojunk=False)  # `want` indexed once
    for i in range(max(1, len(lines) - size + 1)):
        matcher.set_seq1("\n".join(lines[i : i + size]))
        if matcher.real_quick_ratio() <= best or matcher.quick_ratio() <= best:
            continue
        ratio = matcher.ratio()
        if ratio > best:
            best, at = ratio, i
    if at < 0 or best < 0.6:
        return ""
    found = lines[at : at + size]
    if best == 1.0:
        original = "".join(text.splitlines(keepends=True)[at : at + size])
        file_newline = "CRLF" if "\r\n" in original else "LF"
        old_newline = "CRLF" if "\r\n" in old else "LF"
        return (
            f". Closest text: lines {at + 1}-{at + size} match except for line endings "
            f"(the file has {file_newline} there, your old text has {old_newline})"
        )
    diff = "\n".join(difflib.unified_diff(want.split("\n"), found, "your old", "the file", lineterm="", n=1))
    if len(diff) > 2000:
        diff = diff[:2000] + "\n…"
    return (
        f". Closest text: lines {at + 1}-{at + size}, {round(best * 100)}% alike; differences "
        f"(- yours, + the file):\n{diff}"
    )


AMBIGUOUS_LINES = 10  # line numbers listed when old text occurs more than once


def _lines_of(haystack: str, needle: str, limit: int = AMBIGUOUS_LINES) -> list[int]:
    """The line numbers where the first `limit` non-overlapping copies of `needle` start."""
    lines, pos = [], 0
    while len(lines) < limit:
        at = haystack.find(needle, pos)
        if at < 0:
            break
        lines.append(haystack.count("\n", 0, at) + 1)
        pos = at + max(1, len(needle))
    return lines


def _apply_edit(
    text: str, path: str, old: str, new: str, replace_all: bool, label: str, closest: bool = True
) -> tuple[str, dict]:
    """One edit applied to `text`. A miss raises FsError with hints; closest=False leaves out the
    (slow, long) closest-text search, for the later misses of a multi-edit call."""
    if old == new:
        raise FsError(f"{label}old and new are identical")
    if not old:
        raise FsError(f"{label}old must not be empty; use fs_write to create or overwrite a file")
    if "\r\n" in text and "\r\n" not in old:
        old = old.replace("\n", "\r\n")
        new = new.replace("\r\n", "\n").replace("\n", "\r\n")
    count = text.count(old)
    normalized_text = None
    if count == 0:
        normalized_text = text.replace("\r\n", "\n")
        normalized_old = old.replace("\r\n", "\n")
        count = normalized_text.count(normalized_old)
    if count == 0:
        hint = ""
        first = old.strip().splitlines()[0].strip() if old.strip() else ""
        if first and first in text:
            line_no = text[: text.index(first)].count("\n") + 1
            hint = f" (its first line appears near line {line_no}; check whitespace/indentation)"
        if '\\"' in old and '\\"' not in text:
            hint += '. old has \\" (a backslash before a quote) and the file has none: the quotes were escaped twice'
        raise FsError(f"{label}old text not found in {path}{hint}{_closest(text, old) if closest else ''}")
    if count > 1 and not replace_all:
        if normalized_text is None:
            lines = _lines_of(text, old)
        else:
            lines = _lines_of(normalized_text, old.replace("\r\n", "\n"))  # same line numbers
        where = ", ".join(map(str, lines)) + (", …" if count > len(lines) else "")
        raise FsError(
            f"{label}old text occurs {count} times in {path} (lines {where}); add context to make it "
            "unique or pass replace_all=true"
        )
    if normalized_text is not None:
        crlfs = [match.start() - n for n, match in enumerate(re.finditer("\r\n", text))]
        normalized_new = new.replace("\r\n", "\n")
        pieces = []
        previous = 0
        for match in re.finditer(re.escape(normalized_old), normalized_text):
            start = match.start() + bisect_left(crlfs, match.start())
            end = match.end() + bisect_left(crlfs, match.end())
            if not pieces:
                first_at = start
            replacement = normalized_new
            if "\r\n" in text[start:end]:
                replacement = replacement.replace("\n", "\r\n")
            pieces.extend((text[previous:start], replacement))
            previous = end
        pieces.append(text[previous:])
        updated = "".join(pieces)
    else:
        first_at = text.index(old)
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    return updated, {"replacements": count if replace_all else 1, "line": text[:first_at].count("\n") + 1}


@dataclass
class _Planned:
    """One file's edits worked out in memory: nothing is written yet."""

    path: str
    text: str
    encoding: str
    data: bytes
    original: str
    results: list[dict]
    skipped: list[int]
    ops: list[tuple[str, str, bool]]


EDIT_MISSES_IN_FULL = 3  # misses after these are reported in one line, without the closest text


def _ops(old: str | None, new: str | None, replace_all: bool, edits: list[dict] | None) -> list:
    if edits:
        ops = [(e.get("old") or "", e.get("new") or "", bool(e.get("replace_all"))) for e in edits]
        # old/new repeating one of the edits is harmless; anything else is ambiguous
        if (old is not None or new is not None) and not any((o, nw) == (old, new) for o, nw, _ in ops):
            raise FsError("give either old/new or edits, not both")
        return ops
    if old is None or new is None:
        raise FsError("give old and new (or edits=[{old, new}, ...])")
    return [(old, new, replace_all)]


def _plan(path: str, ops: list, expected_sha256: str | None) -> _Planned:
    from .redact import refuse_placeholders

    refuse_placeholders(*(o for op in ops for o in op[:2]))
    text, encoding, data = _read_text_bytes(path)
    original = text
    if (
        expected_sha256
        and expected_sha256.strip()
        and hashlib.sha256(data).hexdigest() != expected_sha256.strip().lower()
    ):
        raise FsError(f"{path} changed since you read it; read it again before editing")
    results, skipped = [], []
    failed: list[tuple[int, str]] = []
    for n, (o, nw, ra) in enumerate(ops, 1):
        if o == nw and o:
            skipped.append(n)  # an edit that changes nothing: skipped, not a reason to drop the rest
            continue
        label = f"edit {n}: " if len(ops) > 1 else ""
        try:
            text, info = _apply_edit(text, path, o, nw, ra, label, closest=len(failed) < EDIT_MISSES_IN_FULL)
        except FsError as exc:
            # keep checking the edits after a miss, so one answer lists every miss (the 11-29 logs:
            # 52 of 91 failed multi-edit calls stopped at an edit with more after it, never checked)
            message = str(exc)
            if failed:
                before = [str(k) for k, _ in failed]
                message += (
                    f" (checked without edit{'s' if len(before) > 1 else ''} {', '.join(before)}, "
                    f"which failed)"
                )
            failed.append((n, message))
            continue
        results.append(info)
    if len(failed) == 1:
        raise FsError(failed[0][1])
    if failed:
        raise FsError(
            f"{len(failed)} of {len(ops)} edits failed and nothing was written:\n"
            + "\n".join(message for _, message in failed)
        )
    return _Planned(path, text, encoding, data, original, results, skipped, ops)


def _unchanged(p: _Planned) -> dict:
    return {
        "path": p.path,
        "replacements": 0,
        "sha256": hashlib.sha256(p.data).hexdigest(),
        "note": "nothing to change: old and new are identical; the file was not written",
    }


def _notes(p: _Planned, out: dict) -> dict:
    if p.skipped:
        out["skipped"] = f"edit {', '.join(map(str, p.skipped))}: old and new are identical, nothing to do"
    if any('\\"' in nw and '\\"' not in o for o, nw, _ in p.ops) and '\\"' not in p.original:
        out["warning"] = (
            'the new text has \\" (a backslash before a quote) the file never had: check the quotes were not escaped twice'
        )
    if len(p.results) > 1:
        out["edits"] = p.results
    return out


PREVIEW_CHARS = 6000


def _preview(p: _Planned, budget: int = PREVIEW_CHARS) -> dict:
    """dry_run: what the edit would change, as a unified diff; nothing is written."""
    if not p.results:
        return {**_unchanged(p), "dry_run": True}
    name = os.path.basename(p.path)
    diff = "".join(
        difflib.unified_diff(
            p.original.splitlines(keepends=True),
            p.text.splitlines(keepends=True),
            f"a/{name}",
            f"b/{name}",
            n=2,
        )
    )
    out = {
        "path": p.path,
        "dry_run": True,
        "replacements": sum(r["replacements"] for r in p.results),
        "line": p.results[0]["line"],
        "diff": diff
        if len(diff) <= budget
        else diff[:budget] + f"\n… ({len(diff) - budget} more characters)",
    }
    return _notes(p, out)


def _write_planned(p: _Planned) -> dict:
    write_enc, note = write_text_like(p.path, p.text, p.encoding)
    out = {
        "path": p.path,
        "replacements": sum(r["replacements"] for r in p.results),
        "line": p.results[0]["line"],
        "encoding": write_enc,
        "sha256": sha256_of(p.path),
    }
    _notes(p, out)
    if note:
        out["note"] = note
    return out


def fs_edit(
    path: str,
    old: str | None = None,
    new: str | None = None,
    replace_all: bool = False,
    edits: list[dict] | None = None,
    expected_sha256: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Replace exact snippets. Fails loudly when one is missing or ambiguous; with several
    `edits` either all apply or the file is left untouched. dry_run: show the diff, write nothing."""
    p = _plan(path, _ops(old, new, replace_all, edits), expected_sha256)
    if dry_run:
        return _preview(p)
    return _write_planned(p) if p.results else _unchanged(p)


EDIT_FILES_MAX = 50


def fs_edit_files(files: list[dict], dry_run: bool = False) -> dict:
    """Edits in several files at once: every file's edits are worked out first, and if any fails
    nothing is written. Should writing one file fail after others were written (a file locked by
    another program), those are put back as they were. Two entries for one file are applied in
    order, as one. From the 2026-11-01 review: 15 cards and 38 places were changed with scripts the
    AI wrote itself, and those failed six times on their first run."""
    if not files:
        raise FsError("give files=[{path, old, new} or {path, edits: [...]}, ...]")
    if len(files) > EDIT_FILES_MAX:
        raise FsError(f"at most {EDIT_FILES_MAX} files in one call")
    merged: dict[str, tuple[str, list, str | None]] = {}
    for n, entry in enumerate(files, 1):
        path = entry.get("path")
        if not path:
            raise FsError(f"file {n} has no path")
        key = os.path.normcase(os.path.abspath(os.path.expanduser(path)))
        ops = _ops(entry.get("old"), entry.get("new"), bool(entry.get("replace_all")), entry.get("edits"))
        if key in merged:
            first, before, sha = merged[key]
            merged[key] = (first, before + ops, sha)
        else:
            merged[key] = (path, ops, entry.get("expected_sha256"))
    planned, failed = [], []
    for path, ops, sha in merged.values():
        try:
            planned.append(_plan(path, ops, sha))
        except FsError as exc:
            failed.append(f"{path}: {exc}")
    if failed:
        raise FsError(
            f"nothing was written ({len(failed)} of {len(merged)} file(s) failed): " + " | ".join(failed)
        )
    if dry_run:
        budget = max(1500, PREVIEW_CHARS * 2 // max(1, len(planned)))
        return {"dry_run": True, "files": [_preview(p, budget) for p in planned]}
    done: list[tuple[_Planned, dict]] = []
    for p in planned:
        if not p.results:
            continue
        try:
            done.append((p, _write_planned(p)))
        except (OSError, FsError) as exc:
            restored, stuck = [], []
            for back, _ in done:
                try:
                    write_bytes_atomic(back.path, back.data, create_dirs=False)
                    restored.append(back.path)
                except OSError:
                    stuck.append(back.path)
            message = f"writing {p.path} failed ({exc}); "
            message += f"the {len(restored)} file(s) written before it were put back as they were"
            if stuck:
                message += f", except {', '.join(stuck)}, which keep the new text"
            raise FsError(message) from exc
    out = {
        "files": [result for _, result in done],
        "replacements": sum(r["replacements"] for _, r in done),
    }
    unchanged = [p.path for p in planned if not p.results]
    if unchanged:
        out["unchanged"] = unchanged
    return out


# ------------------------------------------------------------------ listing and finding

_AGE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|min|h|d|w)\s*$", re.IGNORECASE)


def parse_since(value: str) -> float:
    """A point in time from "30m", "2h", "3d", "1w" (ago) or a date/time such as
    "2026-10-05" or "2026-10-05 13:30"."""
    m = _AGE.match(value)
    if m:
        unit = {"s": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2).lower()]
        return time.time() - float(m.group(1)) * unit
    try:
        return datetime.fromisoformat(value.strip().replace("/", "-")).timestamp()
    except ValueError as exc:
        raise FsError(f"newer_than must look like 2h, 3d or 2026-10-05 13:30, not {value!r}") from exc


def _modified(st: os.stat_result) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))


def fs_list(
    path: str = ".",
    depth: int = 1,
    pattern: str | None = None,
    show_hidden: bool = False,
    limit: int = 500,
    sort: str = "name",
    newer_than: str | None = None,
    kind: str = "all",
) -> dict:
    if sort not in ("name", "mtime", "size"):
        raise FsError("sort is name, mtime or size")
    if kind not in ("all", "file", "dir"):
        raise FsError("kind is all, file or dir")
    root = Path(_p(path))
    if not root.is_dir():
        if not root.is_file():
            raise FsError(f"no such folder: {path}")
        st = root.stat()  # a file: describe it rather than fail
        return {
            "root": winenv.display_path(str(root.parent)),
            "entries": [{"path": root.name, "type": "file", "size": st.st_size, "modified": _modified(st)}],
            "note": f"{path} is a file, not a folder: fs_read reads it",
        }
    since = parse_since(newer_than) if newer_than else None
    # sorting by time or size has to see everything before keeping `limit` entries
    cap = limit if sort == "name" else max(limit, 20_000)
    entries: list[dict] = []
    stamps: list[float] = []
    truncated = False

    def walk(directory: Path, level: int) -> None:
        nonlocal truncated
        try:
            children = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except (PermissionError, OSError) as exc:
            entries.append({"path": winenv.display_path(str(directory)), "error": str(exc)})
            stamps.append(0.0)
            return
        for child in children:
            if not show_hidden and child.name.startswith("."):
                continue
            if len(entries) >= cap:
                truncated = True
                return
            is_dir = child.is_dir()
            try:
                st = child.stat()
            except OSError:
                st = None
            shown = kind == "all" or (kind == "dir") == is_dir
            if pattern and (not is_dir or kind == "dir") and not fnmatch.fnmatch(child.name, pattern):
                shown = False
            if since is not None and st is not None and st.st_mtime < since and (kind == "dir" or not is_dir):
                shown = False
            if shown:
                rel = os.path.relpath(child, root)
                item: dict = {"path": rel + ("/" if is_dir else ""), "type": "dir" if is_dir else "file"}
                if st is not None:
                    if not is_dir:
                        item["size"] = st.st_size
                    item["modified"] = _modified(st)
                entries.append(item)
                stamps.append(st.st_mtime if st is not None else 0.0)
            if (
                is_dir
                and level < depth
                and child.name not in (".git", "node_modules", ".venv", "__pycache__")
            ):
                walk(child, level + 1)

    walk(root, 1)
    if sort == "mtime":
        entries = [e for _, e in sorted(zip(stamps, entries, strict=True), key=lambda p: p[0], reverse=True)]
    elif sort == "size":
        entries.sort(key=lambda e: e.get("size", -1), reverse=True)
    if len(entries) > limit:
        entries = entries[:limit]
        truncated = True
    kept = within_budget(entries, lambda e: width(json.dumps(e, ensure_ascii=False)) + 2)
    out = {"root": winenv.display_path(str(root)), "entries": entries[:kept]}
    if kept < len(entries):
        out["truncated"] = (
            f"stopped at {kept} entries, all one result holds; narrow with pattern/depth/newer_than"
        )
    elif truncated:
        out["truncated"] = f"stopped at {limit} entries; narrow with pattern/depth/newer_than"
    return out


def within_budget(items: list, size, budget: int = OUTPUT_BUDGET) -> int:
    """How many of the items fit in one tool result (at least one), each taking size(item)."""
    used = 0
    for i, item in enumerate(items):
        used += size(item)
        if used > budget and i:
            return i
    return len(items)


def fs_find(
    name: str,
    path: str = ".",
    max_depth: int | None = None,
    kind: str = "all",
    newer_than: str | None = None,
    max_results: int = 200,
    show_hidden: bool = False,
    budget_s: float = FIND_BUDGET_S,
) -> dict:
    """Find files/folders by name below `path`: a glob (*.py, report-*.xlsx) or, without
    wildcards, any name containing the text. Case-insensitive."""
    if kind not in ("all", "file", "dir"):
        raise FsError("kind is all, file or dir")
    if not name:
        raise FsError("name is empty")
    root = _p(path)
    if not os.path.isdir(root):
        raise FsError(f"not a directory: {path}")
    needle = name.lower()
    wildcard = any(c in name for c in "*?[")
    since = parse_since(newer_than) if newer_than else None
    deadline = time.monotonic() + budget_s
    matches: list[dict] = []
    scanned = skipped = 0
    stack: list[tuple[str, int]] = [(root, 0)]
    timed_out = truncated = False
    while stack and not truncated:
        if time.monotonic() > deadline:
            timed_out = True
            break
        directory, level = stack.pop()
        scanned += 1
        try:
            with os.scandir(directory) as it:
                children = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            skipped += 1
            continue
        subdirs = []
        for entry in children:
            if not show_hidden and entry.name.startswith("."):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            lowered = entry.name.lower()
            hit = fnmatch.fnmatchcase(lowered, needle) if wildcard else needle in lowered
            if hit and (kind == "all" or (kind == "dir") == is_dir):
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    st = None
                if since is None or (st is not None and st.st_mtime >= since):
                    rel = winenv.display_path(os.path.relpath(entry.path, root))
                    item: dict = {"path": rel + ("/" if is_dir else ""), "type": "dir" if is_dir else "file"}
                    if st is not None:
                        if not is_dir:
                            item["size"] = st.st_size
                        item["modified"] = _modified(st)
                    matches.append(item)
                    if len(matches) >= max_results:
                        truncated = True
                        break
            if is_dir and entry.name not in _SKIP_DIRS and (max_depth is None or level + 1 < max_depth):
                subdirs.append(entry.path)
        stack.extend((d, level + 1) for d in reversed(subdirs))
    out: dict = {
        "root": winenv.display_path(root),
        "matches": matches,
        "count": len(matches),
        "scanned_dirs": scanned,
    }
    if skipped:
        out["unreadable_dirs"] = skipped
    if truncated:
        out["truncated"] = f"stopped at {max_results} matches; narrow name, path or max_depth"
    if timed_out:
        out["timed_out"] = (
            f"searched for {budget_s:.0f}s and stopped; these are the matches so far. "
            "Narrow path or max_depth to search the rest"
        )
    return out


def fs_stat(path: str, hash: str | None = None) -> dict:
    full = _p(path)
    if not os.path.exists(full):
        return {"path": path, "exists": False}
    st = os.stat(full)
    out = {
        "path": path,
        "exists": True,
        "type": "dir" if os.path.isdir(full) else "file",
        "size": st.st_size,
        "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
        "absolute": winenv.display_path(full),
    }
    if hash:
        if hash not in ("sha256", "md5", "sha1"):
            raise FsError("hash is sha256, md5 or sha1")
        if out["type"] != "file":
            raise FsError(f"{path} is a directory; hash needs a file")
        digest = hashlib.new(hash)
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        out[hash] = digest.hexdigest()
    return out


# ------------------------------------------------------------------ search


def _decode_match(line: bytes) -> str:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return line.decode("gb18030")
        except UnicodeDecodeError:
            return line.decode("utf-8", errors="replace")


_LINE_NO = re.compile(rb"(\d+)([:-])")
_MATCH_LINE = re.compile(r"^(?:.*?:)?\d+:")  # `path:12:text`, or `12:text` when one file is searched


def _decode_path(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:  # not what ripgrep writes on Windows, but never fail over a name
        return raw.decode("mbcs" if winenv.IS_WINDOWS else "utf-8", errors="replace")


def _rel(path: str) -> str:
    return path[2:] if path.startswith(("./", ".\\")) else path


class _RgOutput:
    """ripgrep's --null output turned into `path:line:text` (`path-line-text` for context lines):
    the path and the text are decoded on their own, so a GBK line no longer garbles the UTF-8
    path in front of it. Counts matches, not context lines."""

    def __init__(self, files_only: bool, single: bool) -> None:
        self.files_only, self.single = files_only, single
        self.lines: list[str] = []
        self.matches = 0

    def add(self, raw: bytes) -> None:
        raw = raw.rstrip(b"\r\n")
        if not raw:
            return
        if self.files_only:
            self.lines.append(_rel(_decode_path(raw.rstrip(b"\0"))))
            self.matches += 1
            return
        if raw == b"--":
            self.lines.append("--")
            return
        path, nul, rest = raw.partition(b"\0")
        m = _LINE_NO.match(rest) if nul else None
        if m is None:
            self.lines.append(_decode_match(raw))
            return
        number, mark = m.group(1).decode(), m.group(2).decode()
        text = _decode_match(rest[m.end() :])
        where = "" if self.single else _rel(_decode_path(path)) + mark
        self.lines.append(f"{where}{number}{mark}{text}")
        if mark == ":":
            self.matches += 1


def _run_rg(
    argv: list[str], max_results: int, budget_s: float, cwd: str | None = None, out: _RgOutput | None = None
) -> tuple[list[str], int | None, str, bool]:
    """Run ripgrep (with --null), keeping what it found when it runs out of time or finds enough.
    Returns (lines, returncode or None when stopped early, stderr, timed_out)."""
    out = out or _RgOutput(False, False)
    kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if winenv.IS_WINDOWS else {}
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=winenv.build_env(),
        **kwargs,
    )
    errors: list[bytes] = []
    lock = threading.Lock()
    split = b"\0" if out.files_only else b"\n"  # a list of files is NUL-terminated with --null

    def read_out() -> None:
        assert proc.stdout is not None
        rest = b""
        for chunk in iter(lambda: proc.stdout.read1(65536), b""):
            rest += chunk
            *items, rest = rest.split(split)
            with lock:
                for item in items:
                    out.add(item)
        with lock:
            out.add(rest)

    def read_err() -> None:
        assert proc.stderr is not None
        errors.append(proc.stderr.read())

    readers = [threading.Thread(target=read_out, daemon=True), threading.Thread(target=read_err, daemon=True)]
    for t in readers:
        t.start()
    deadline = time.monotonic() + budget_s
    timed_out = stopped = False
    while proc.poll() is None:
        if out.matches > max_results:
            stopped = True
            break
        if time.monotonic() > deadline:
            timed_out = stopped = True
            break
        time.sleep(0.05)
    if stopped:
        proc.kill()
    proc.wait()
    for t in readers:
        t.join(timeout=2)
    stderr = b"".join(errors).decode("utf-8", errors="replace").strip()
    with lock:
        return list(out.lines), None if stopped else proc.returncode, stderr, timed_out


def _first_matches(lines: list[str], limit: int, files_only: bool) -> tuple[list[str], bool]:
    """The lines of the first `limit` matches (with their context lines); whether more were found."""
    if files_only:
        return lines[:limit], len(lines) > limit
    kept, seen = [], 0
    for line in lines:
        if _MATCH_LINE.match(line):
            seen += 1
            if seen > limit:
                return kept, True
        kept.append(line)
    return kept, False


def fs_search(
    pattern: str,
    path: str = ".",
    glob: str | None = None,
    ignore_case: bool = False,
    literal: bool = False,
    max_results: int = 200,
    context: int = 0,
    files_only: bool = False,
    encoding: str | None = None,
    budget_s: float = SEARCH_BUDGET_S,
) -> dict:
    root = _p(path)
    if not os.path.exists(root):
        raise FsError(f"no such file or folder: {path}")
    rg = shutil.which("rg")
    timed_out = False
    warnings = ""
    engine = "ripgrep"
    single = os.path.isfile(root)
    prefix = winenv.display_path(root).rstrip("\\/")
    if rg:
        # searched from inside the root: paths come back relative to it, and a glob with folders
        # in it (src/**/*.c, {user,lib}/**/*.h) means what it says
        cwd, target = (os.path.dirname(root), os.path.basename(root)) if single else (root, ".")
        argv = [
            rg,
            "--line-number",
            "--no-heading",
            "--null",
            "--color",
            "never",
            "--max-columns",
            "400",
            "--max-columns-preview",
        ]
        if ignore_case:
            argv.append("-i")
        if literal:
            argv.append("-F")
        if glob:
            argv += ["--glob", glob]
        if files_only:
            argv.append("--files-with-matches")
        elif context:
            argv.append(f"--context={int(context)}")
        if encoding:
            argv += ["--encoding", encoding]
        began = time.monotonic()

        def search(extra: list[str], budget: float):
            out = _RgOutput(files_only, single)
            return _run_rg(argv + extra + ["-e", pattern, target], max_results, budget, cwd, out)

        lines, code, stderr, timed_out = search([], budget_s)
        if code == 2 and not lines and re.search(r"look-?around|backreference", stderr, re.IGNORECASE):
            engine = "ripgrep (pcre2)"
            argv.append("--pcre2")
            lines, code, stderr, timed_out = search([], budget_s)
        if code not in (None, 0, 1):
            if not lines:
                raise FsError(stderr or "ripgrep failed")
            warnings = stderr[-600:]  # e.g. some files could not be read; the matches still count
        # Chinese in GBK/GB18030 files (common in embedded C sources): ripgrep reads UTF-8, so a
        # non-ASCII pattern finds nothing there. Those files are searched once more, read as GB18030.
        left = budget_s - (time.monotonic() - began)
        if not encoding and not pattern.isascii() and not timed_out and left > 1:
            more, _, _, more_timed_out = search(["--encoding", "gb18030"], left)
            known = set(lines)
            extra = [line for line in more if line not in known]
            if files_only or any(_MATCH_LINE.match(line) for line in extra):
                if extra:
                    lines = lines + (["--"] if context and lines and not files_only else []) + extra
                    engine += " + gb18030"
            timed_out = timed_out or more_timed_out
    else:
        lines = list(
            _py_search(pattern, root, glob, ignore_case, literal, max_results + 1, context, files_only)
        )
        engine = "python"
    results, more = _first_matches(lines, max_results, files_only)
    kept = within_budget(results, lambda line: width(line) + 4)
    out = {"root": prefix, "engine": engine, "matches": results[:kept], "count": kept}
    if kept < len(results):
        out["truncated"] = (
            f"the first {kept} lines are all one result holds; narrow the pattern, path or glob, "
            "or files_only=true"
        )
    elif more:
        out["truncated"] = f"more than {max_results} matches; narrow the pattern, path or glob"
    if timed_out:
        out["timed_out"] = (
            f"searched for {budget_s:.0f}s and stopped; these are the matches so far. "
            "Narrow path or glob to search the rest"
        )
    if warnings:
        out["warnings"] = warnings
    return out


def _brace(glob: str) -> list[str]:
    """{a,b} alternatives spelled out, as ripgrep reads a glob: src/*.{c,h} -> src/*.c, src/*.h."""
    m = re.search(r"\{([^{}]*)\}", glob)
    if not m:
        return [glob]
    return [g for part in m.group(1).split(",") for g in _brace(glob[: m.start()] + part + glob[m.end() :])]


def _glob_regex(glob: str) -> re.Pattern:
    """A glob as a regex on a /-separated path: ** spans folders, * and ? stay within one."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "[" and "]" in glob[i + 2 :]:
            end = glob.index("]", i + 2)
            body = glob[i + 1 : end]
            out, i = out + "[" + ("^" + body[1:] if body.startswith("!") else body) + "]", end + 1
        else:
            out += {"*": "[^/]*", "?": "[^/]"}.get(glob[i]) or re.escape(glob[i])
            i += 1
    return re.compile(out + r"\Z")


def _globber(glob: str | None):
    """keep(rel, folder=False) as ripgrep's --glob decides: a glob with a / is matched against the
    path from the searched folder, one without against the name; !glob leaves out what it
    matches (folders too)."""
    if not glob:
        return lambda rel, folder=False: True
    exclude = glob.startswith("!")
    patterns = [("/" in g, _glob_regex(g.lstrip("/"))) for g in _brace(glob[1:] if exclude else glob)]

    def keep(rel: str, folder: bool = False) -> bool:
        name = rel.rsplit("/", 1)[-1]
        hit = any(rx.match(rel if whole else name) for whole, rx in patterns)
        if folder:
            return not (exclude and hit)
        return hit != exclude

    return keep


def _py_files(root: str, keep):
    """(full path, path from root) of the files to search under root."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in ("node_modules", "__pycache__")
            and keep(os.path.relpath(os.path.join(dirpath, d), root).replace(os.sep, "/"), folder=True)
        ]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if keep(rel.replace(os.sep, "/")):
                yield full, rel


def _py_search(pattern, root, glob, ignore_case, literal, cap, context=0, files_only=False):
    """ripgrep's search where it is not installed, answered the way fs_search answers with it:
    paths from root (none when root is one file), the same globs, GBK files decoded."""
    flags = re.IGNORECASE if ignore_case else 0
    regex = re.compile(re.escape(pattern) if literal else pattern, flags)
    files = [(root, None)] if os.path.isfile(root) else _py_files(root, _globber(glob))
    found = 0
    for full, rel in files:
        try:
            with open(full, "rb") as fh:
                data = fh.read(2_000_000)
        except OSError:
            continue
        if _is_binary(data):
            continue
        text, _ = _decode(data)
        lines = text.splitlines()
        for no, line in enumerate(lines, 1):
            if not regex.search(line):
                continue
            if files_only:
                yield rel or os.path.basename(full)  # as ripgrep names one file it searched
                found += 1
                break
            for before in range(max(1, no - context), no):
                yield f"{rel + '-' if rel else ''}{before}-{lines[before - 1][:400]}"
            yield f"{rel + ':' if rel else ''}{no}:{line[:400]}"
            for after in range(no + 1, min(len(lines), no + context) + 1):
                yield f"{rel + '-' if rel else ''}{after}-{lines[after - 1][:400]}"
            found += 1
            if found >= cap:
                return
        if found >= cap:
            return


# ------------------------------------------------------------------ managing files


def _guard(full: str) -> None:
    """Refuse to delete or move a drive root, the home folder or the Windows folder."""
    resolved = os.path.normcase(os.path.abspath(winenv.display_path(full))).rstrip("\\/")
    protected = {
        os.path.normcase(os.path.abspath(p)).rstrip("\\/")
        for p in (os.path.expanduser("~"), os.environ.get("SystemRoot", r"C:\Windows"))
        if p
    }
    is_root = not resolved or os.path.dirname(resolved) == resolved or re.fullmatch(r"(?i)[a-z]:", resolved)
    if is_root or resolved in protected:
        raise FsError(f"refusing to change {winenv.display_path(full)}: it is a drive root or system folder")


def _recycle(full: str) -> None:
    """Move to the Recycle Bin (Explorer's delete), so a mistake can be undone."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    plain = winenv.display_path(full)
    if len(plain) >= 260:
        raise FsError("the Recycle Bin cannot take paths this long; pass permanent=true to delete it")
    op = SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = plain + "\0"  # the list is double-NUL terminated; ctypes adds the second
    # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI | WANTNUKEWARNING: without the last one, what the
    # Recycle Bin cannot take (too big, a drive without one) is deleted for good without a word
    op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400 | 0x4000
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code or op.fAnyOperationsAborted:
        raise FsError(f"could not move {plain} to the Recycle Bin (code {code:#x})")


def _force_writable(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def fs_op(
    action: str,
    path: str,
    to: str | None = None,
    overwrite: bool = False,
    recursive: bool = False,
    permanent: bool = False,
) -> dict:
    """copy | move | delete | mkdir, without a shell in between."""
    full = _p(path)
    if action == "mkdir":
        existed = os.path.isdir(full)
        os.makedirs(full, exist_ok=True)
        return {"action": action, "path": path, "created": not existed}
    if action not in ("copy", "move", "delete"):
        raise FsError("action is copy, move, delete or mkdir")
    if not os.path.lexists(full):
        raise FsError(f"no such file or directory: {path}")
    is_dir = os.path.isdir(full) and not os.path.islink(full)
    if action == "delete":
        _guard(full)
        if is_dir and not recursive and any(os.scandir(full)):
            raise FsError(f"{path} is a folder that is not empty; pass recursive=true to delete it")
        if winenv.IS_WINDOWS and not permanent:
            _recycle(full)
            return {"action": action, "path": path, "recycled": True}
        if is_dir:
            shutil.rmtree(full, onexc=_force_writable)
        else:
            try:
                os.remove(full)
            except PermissionError:
                os.chmod(full, stat.S_IWRITE)
                os.remove(full)
        out = {"action": action, "path": path, "recycled": False}
        if not winenv.IS_WINDOWS and not permanent:
            out["note"] = "deleted permanently (this system has no Recycle Bin)"
        return out
    if not to:
        raise FsError(f"{action} needs `to`")
    dest = _p(to)
    if os.path.isdir(dest):
        dest = os.path.join(dest, os.path.basename(full.rstrip("\\/")))
    if os.path.lexists(dest) and not overwrite:
        raise FsError(f"{winenv.display_path(dest)} already exists; pass overwrite=true to replace it")
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    if action == "copy":
        if is_dir:
            shutil.copytree(full, dest, dirs_exist_ok=overwrite)
        else:
            shutil.copy2(full, dest)
    else:
        _guard(full)
        if is_dir and os.path.isdir(dest):
            raise FsError(
                f"{winenv.display_path(dest)} is an existing folder; remove it first or move elsewhere"
            )
        if os.path.isfile(dest) and not is_dir:
            os.replace(full, dest)
        else:
            shutil.move(full, dest)
    return {
        "action": action,
        "path": path,
        "to": winenv.display_path(dest),
        "type": "dir" if is_dir else "file",
    }
