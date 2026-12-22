"""Edits one entry in a program's JSON or TOML settings file and leaves every other byte as it was.

Each edit changes only the text of its own entry. The result is then parsed and must equal the old settings
with that one entry changed, so a file laid out in a way the edit does not understand is refused, never damaged.
Runs on the computer being connected, under whatever Python 3.8 or newer is there: standard library only.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import time

try:
    import tomllib
except ImportError:  # Python before 3.11
    import tomli as tomllib  # type: ignore[no-redef]

BOM = "\ufeff"


class Refused(Exception):
    """The file is left as it is; the message says why, in a sentence for the person running this."""


# ------------------------------------------------------------------------------------------------ files
def read(path: str) -> str | None:
    """The file's text with its own line ends, or None when there is no file."""
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text") from None
    except OSError as err:
        raise Refused(f"{path} cannot be read ({err.strerror})") from None


def write(path: str, text: str, mode: int = 0o600) -> None:
    """Replace the file whole, through a file beside it. A symbolic link stays one and its target is replaced."""
    target = os.path.realpath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fresh = f"{target}.{os.getpid()}.tmp"
    try:
        fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.chmod(fresh, mode)
        os.replace(fresh, target)
    except OSError as err:
        with contextlib.suppress(OSError):
            os.remove(fresh)
        raise Refused(f"{path} cannot be written ({err.strerror})") from None


def mode_of(path: str) -> int | None:
    try:
        return os.stat(path).st_mode & 0o777
    except OSError:
        return None


def back_up(path: str, label: str) -> str:
    """A copy beside the file, readable by its owner only: settings hold keys."""
    copy = f"{path}.before-{label}-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        shutil.copyfile(path, copy)
        os.chmod(copy, 0o600)
    except OSError as err:
        raise Refused(f"{path} cannot be copied to {copy} ({err.strerror})") from None
    return copy


@contextlib.contextmanager
def held(path: str, seconds: float = 10):
    """Claude Code's own lock on its settings file: a folder named after it. One older than that is a leftover."""
    lock = os.path.realpath(path) + ".lock"
    until = time.monotonic() + seconds
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            if time.monotonic() > until:
                raise Refused(f"{path} is in use by a running Claude Code (delete {lock} if none is running)") from None
            with contextlib.suppress(OSError):
                if time.time() - os.stat(lock).st_mtime > seconds:
                    os.rmdir(lock)
                    continue
            time.sleep(0.1)
        except OSError:  # no folder yet, so nothing else is writing there
            lock = ""
            break
    try:
        yield
    finally:
        if lock:
            with contextlib.suppress(OSError):
                os.rmdir(lock)


def newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


# ------------------------------------------------------------------------------------------------- JSON
def _constant(name: str):
    raise ValueError(f"{name} is not JSON")


_DECODER = json.JSONDecoder(parse_constant=_constant)
_SPACE = re.compile(r"[ \t\r\n]*")


def json_load(path: str, text: str | None) -> dict:
    body = (text or "").lstrip(BOM)
    if not body.strip():
        return {}
    try:
        doc = json.loads(body, parse_constant=_constant)
    except (ValueError, RecursionError) as err:
        raise Refused(f"{path} is not valid JSON ({err})") from None
    if not isinstance(doc, dict):
        raise Refused(f"{path} does not hold a JSON object")
    return doc


def _members(text: str, at: int) -> tuple[list[tuple[str, int, int, int]], int]:
    """The members of the object whose `{` is at `at`: (name, where the name starts, value start, value end),
    and where its `}` is. The text is already known to parse."""
    found, i = [], _SPACE.match(text, at + 1).end()
    while text[i] != "}":
        name, end = _DECODER.raw_decode(text, i)
        start = _SPACE.match(text, _SPACE.match(text, end).end() + 1).end()  # past the colon
        stop = _DECODER.raw_decode(text, start)[1]
        found.append((name, i, start, stop))
        i = _SPACE.match(text, stop).end()
        if text[i] == ",":
            i = _SPACE.match(text, i + 1).end()
    return found, i


def _indent(text: str, at: int) -> str | None:
    """The white space a line starts with when `at` is the first thing on it, else None."""
    line = text.rfind("\n", 0, at) + 1
    lead = text[line:at]
    return lead if line and not lead.strip() else None


def _find(text: str, keys: list[str]) -> tuple[int, list[tuple[str, int, int, int]], int, int]:
    """Descend while the keys exist: (the last object's `{`, its members, its `}`, how many keys were found)."""
    at = _SPACE.match(text, len(BOM) if text.startswith(BOM) else 0).end()
    for depth, key in enumerate(keys):
        members, close = _members(text, at)
        same = [m for m in members if m[0] == key]
        if len(same) > 1:
            raise Refused(f"it has {key!r} twice")
        if not same or depth == len(keys) - 1:
            return at, members, close, depth + len(same)
        if text[same[0][2]] != "{":
            raise Refused(f"its {key!r} is not an object")
        at = same[0][2]
    raise AssertionError("no keys")


def _without(doc: dict, keys: list[str], prune: bool) -> dict:
    """`doc` without the entry at `keys`; with `prune`, without the objects that leaves empty."""
    doc = dict(doc)
    if len(keys) == 1:
        doc.pop(keys[0], None)
    elif keys[0] in doc:
        inner = _without(doc[keys[0]], keys[1:], prune)
        if inner or not prune:
            doc[keys[0]] = inner
        else:
            del doc[keys[0]]
    return doc


def _with(doc: dict, keys: list[str], value: object) -> dict:
    doc = dict(doc)
    doc[keys[0]] = value if len(keys) == 1 else _with(doc.get(keys[0], {}), keys[1:], value)
    return doc


def json_set(path: str, text: str | None, keys: list[str], value: object) -> str:
    """The text with `value` at `keys`, in the file's own indentation."""
    before = json_load(path, text)
    body = text if text and text.lstrip(BOM).strip() else "{}\n"
    try:
        at, members, close, found = _find(body, keys)
    except Refused as err:
        raise Refused(f"{path} was left alone: {err}") from None
    want = _with(before, keys, value)
    eol, outer = newline(body), _indent(body, close) or ""
    lead = _indent(body, members[0][1]) if members else outer + "  "
    unit = lead[len(outer) :] if lead and lead.startswith(outer) and len(lead) > len(outer) else "  "
    for key in reversed(keys[found + 1 :]):  # objects that are not there yet
        value = {key: value}
    dumped = json.dumps(value, ensure_ascii=False, indent=None if lead is None else unit).replace("\n", eol + (lead or ""))
    if found == len(keys):
        start, stop = next((m[2], m[3]) for m in members if m[0] == keys[-1])
        after = body[:start] + dumped + body[stop:]
    else:
        member = json.dumps(keys[found]) + ": " + dumped
        if members:
            last = members[-1][3]
            after = body[:last] + "," + (" " if lead is None else eol + lead) + member + body[last:]
        else:
            after = body[: at + 1] + eol + str(lead) + member + eol + outer + body[close:]
    if json_load(path, after) != want:
        raise Refused(f"{path} is laid out in a way this cannot change safely")
    return after


def json_raw(path: str, text: str | None, keys: list[str]) -> str | None:
    """The entry's own text, or None when it is not there."""
    if not json_load(path, text):
        return None
    _, members, _, found = _find(text or "", keys)
    return next(((text or "")[m[2] : m[3]] for m in members if m[0] == keys[-1]), None) if found == len(keys) else None


def json_remove(path: str, text: str, keys: list[str], prune: bool) -> str:
    """The text without the entry at `keys`; `prune` also takes out the object it leaves empty."""
    before = json_load(path, text)
    _, members, close, found = _find(text, keys)
    if found < len(keys):
        return text
    here = next(i for i, m in enumerate(members) if m[0] == keys[-1])
    if len(members) == 1:
        if prune and len(keys) > 1:
            return json_remove(path, text, keys[:-1], prune)
        after = text[: _find(text, keys)[0] + 1] + text[close:]
    elif here:
        after = text[: members[here - 1][3]] + text[members[here][3] :]
    else:
        after = text[: members[0][1]] + text[members[1][1] :]
    if json_load(path, after) != _without(before, keys, False):
        raise Refused(f"{path} is laid out in a way this cannot change safely")
    return after


def json_restore(path: str, text: str, keys: list[str], raw: str) -> str:
    """The text with the entry's earlier text back in its place."""
    _, members, _, found = _find(text, keys)
    if found < len(keys):
        return text
    start, stop = next((m[2], m[3]) for m in members if m[0] == keys[-1])
    after = text[:start] + raw + text[stop:]
    if json_load(path, after) != _with(json_load(path, text), keys, json.loads(raw)):
        raise Refused(f"{path} is laid out in a way this cannot change safely")
    return after


# ------------------------------------------------------------------------------------------------- TOML
_HEADER = re.compile(r"^[ \t]*\[", re.M)


def toml_load(path: str, text: str | None) -> dict:
    try:
        return tomllib.loads((text or "").lstrip(BOM).replace("\r\n", "\n"))
    except (ValueError, RecursionError) as err:
        raise Refused(f"{path} is not valid TOML ({err})") from None


def _headers(text: str) -> list[int]:
    """Where each table header starts. What stands before a real one parses by itself; before a line inside a long
    string or a list, it does not."""

    def whole(before: str) -> bool:
        try:
            tomllib.loads(before.lstrip(BOM).replace("\r\n", "\n"))
        except (ValueError, RecursionError):
            return False
        return True

    return [m.start() for m in _HEADER.finditer(text) if whole(text[: m.start()])]


def _table(text: str, keys: list[str]) -> tuple[int, int, int] | None:
    """Where the `[a.b]` table starts, where its own settings end, and where the last table inside it ends."""
    name = r"[ \t]*\.[ \t]*".join(rf"(?:{re.escape(k)}|\"{re.escape(k)}\"|'{re.escape(k)}')" for k in keys)
    itself, inside = re.compile(rf"[ \t]*\[[ \t]*{name}[ \t]*\]"), re.compile(rf"[ \t]*\[\[?[ \t]*{name}[ \t]*\.")
    headers = [*_headers(text), len(text)]
    first = next((i for i, h in enumerate(headers) if itself.match(text, h)), None)
    if first is None:
        return None
    last = first + 1
    while inside.match(text, headers[last]):
        last += 1

    def trimmed(start: int, end: int) -> int:
        """Blank lines and comments before the next table belong to that table."""
        lines = text[start:end].splitlines(keepends=True)
        while len(lines) > 1 and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
            end -= len(lines.pop())
        return end

    return headers[first], trimmed(headers[first], headers[first + 1]), trimmed(headers[last - 1], headers[last])


def toml_value(value: object) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {toml_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    raise TypeError(type(value).__name__)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def at(doc: dict, keys: list[str]) -> object:
    """What the parsed settings hold at `keys`; an empty object when nothing is there."""
    for key in keys:
        doc = doc.get(key, {}) if isinstance(doc, dict) else {}
    return doc


def toml_set(path: str, text: str | None, keys: list[str], values: dict[str, object], drop: tuple[str, ...]) -> str:
    """The text with `values` in the table `keys` and the settings in `drop` out of it. Other settings, comments
    and tables stay as they are; a table that is not there goes at the end."""
    text = text or ""
    before = toml_load(path, text)
    old = at(before, keys)
    want = {**{k: v for k, v in old.items() if k not in drop}, **values} if isinstance(old, dict) else values
    eol = newline(text)
    lines = "".join(f"{_toml_key(k)} = {toml_value(v)}{eol}" for k, v in values.items())
    span = _table(text, keys)
    if span:
        stop = span[1]
        head = text.find("\n", span[0]) + 1 or len(text)
        names = "|".join(re.escape(k) for k in {*drop, *values})
        own = re.sub(rf"^[ \t]*[\"']?(?:{names})[\"']?[ \t]*=.*(?:\n|\Z)", "", text[head:stop], flags=re.M)
        top = text[:head]
        after = top + ("" if top.endswith("\n") else eol) + lines + own + text[stop:]
    else:
        gap = "" if not text.strip() else (eol if text.endswith("\n") else eol * 2)
        after = text + gap + "[" + ".".join(map(_toml_key, keys)) + "]" + eol + lines
    try:
        unchanged = toml_load(path, after) == _with(before, keys, want)
    except (Refused, AttributeError, TypeError):
        unchanged = False
    if not unchanged:
        raise Refused(f"{path} has a {'.'.join(keys)} entry written in a way this cannot change safely; delete that entry and run the command again")
    return after


def toml_raw(path: str, text: str | None, keys: list[str]) -> str | None:
    """The table's own text, or None when it is not there."""
    if not at(toml_load(path, text), keys):
        return None
    span = _table(text or "", keys)
    return (text or "")[span[0] : span[2]] if span else None


def toml_replace(path: str, text: str, keys: list[str], raw: str | None) -> str:
    """The text with the table's earlier text back in its place, or without the table when `raw` is None."""
    before = toml_load(path, text)
    span = _table(text, keys)
    if not span:
        return text
    start, _, end = span
    if raw is None:
        eol = newline(text)
        if text[:start].endswith(eol * 2):  # the blank line toml_set put above it
            start -= len(eol)
        after = text[:start] + text[end:]
        safe = _without(toml_load(path, after), keys, True) == _without(before, keys, True)
    else:
        after = text[:start] + raw + text[end:]
        safe = toml_load(path, after) == _with(before, keys, at(toml_load(path, raw), keys))
    if not safe:
        raise Refused(f"{path} is laid out in a way this cannot change safely")
    return after


def in_git(path: str) -> bool:
    """Whether the file, links followed, lies in a git checkout, where its contents may be shared."""
    folder = os.path.dirname(os.path.realpath(path))
    while True:
        if os.path.exists(os.path.join(folder, ".git")):
            return True
        parent = os.path.dirname(folder)
        if parent == folder:
            return False
        folder = parent
