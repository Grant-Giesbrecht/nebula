"""
Validity status: a loud, permanent "be careful with this data" flag.

Tags say what something *is*; validity says whether you should *trust* it.
A measurement gets archived, cited in a lab notebook by URI, and weeks later
a flaw turns up. Deleting the data would break every citation and throw away
a record of how the failure looked -- so instead the file keeps existing,
stays findable, and carries a status that every listing shows up front.

There are four fixed levels (not user-defined, unlike tags -- the point is
that everyone reads them the same way)::

    0 normal    everything imports as normal; no indicator is shown
    1 warning   a caveat: "not sure this ran at the right temperature"
    2 error     a known error, but some of it is usable:
                "the first 3 points are wrong because of X; the rest are fine"
    3 critical  do not use: "wrong conditions recorded, true ones unknown,
                and the house caught fire half-way through"

History, not state
------------------
A status change is a claim someone made at a point in time, and its reason
is the useful part. So changes are *appended* to a per-session log and never
edited or removed; an artefact's current status is simply its latest entry.
Clearing a status means appending a "normal" entry with a reason ("re-checked
the thermometer log, it was fine") -- the warning stays visible in history::

    <session>/validity.yaml

    version: 1
    artifacts:
      sweep.csv:
        - level: 2
          status: error
          reason: first 3 points taken before the amp warmed up
          by: grant
          at: '2026-11-10T14:02:11-07:00'

It lives apart from annotations.yaml on purpose: annotations are freely
rewritten (and the file is deleted when it empties), which is exactly the
wrong behaviour for an audit trail. This file is only ever appended to by
nebula, and a write refuses to proceed over a copy it cannot parse rather
than risk replacing history with a fresh, empty log.

Concurrency matches annotations: write-then-replace, last-write-wins.
"""

from __future__ import annotations

import datetime
import getpass
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

VALIDITY_FILE = "validity.yaml"
VERSION = 1

NORMAL, WARNING, ERROR, CRITICAL = 0, 1, 2, 3

#: Level -> canonical name. Fixed by design: these are not tags.
LEVELS: Dict[int, str] = {
    NORMAL: "normal",
    WARNING: "warning",
    ERROR: "error",
    CRITICAL: "critical",
}

#: Suggested use for each level, shown in help text and the GUI.
DESCRIPTIONS: Dict[int, str] = {
    NORMAL: "no known problems (the default)",
    WARNING: "a caveat -- probably fine, but something is uncertain",
    ERROR: "a known error; some of the data is still usable",
    CRITICAL: "do not use -- the data cannot be trusted",
}

#: Spellings accepted when parsing a level from the CLI or the GUI.
_ALIASES = {
    "0": NORMAL, "normal": NORMAL, "ok": NORMAL, "none": NORMAL, "clear": NORMAL,
    "1": WARNING, "warning": WARNING, "warn": WARNING,
    "2": ERROR, "error": ERROR, "err": ERROR,
    "3": CRITICAL, "critical": CRITICAL, "crit": CRITICAL,
}


class ValidityError(ValueError):
    """A validity change that can't be recorded as asked."""


def parse_level(value) -> int:
    """Turn 0-3, "2", "error", "warn", ... into a level, or raise."""
    if isinstance(value, bool):
        raise ValidityError(f"not a validity level: {value!r}")
    if isinstance(value, int):
        if value in LEVELS:
            return value
        raise ValidityError(f"validity level must be 0-3, not {value}")
    key = str(value or "").strip().lower()
    if key in _ALIASES:
        return _ALIASES[key]
    raise ValidityError(
        f"unknown validity status {value!r}; use one of "
        + ", ".join(f"{n} ({lvl})" for lvl, n in LEVELS.items()))


def level_name(level: int) -> str:
    return LEVELS.get(level, "normal")


# ---------------------------------------------------------------------
# file I/O
# ---------------------------------------------------------------------

def validity_path(session_dir) -> Path:
    return Path(session_dir) / VALIDITY_FILE


def _clean_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """One history entry, normalised, or None if it is unusable."""
    if not isinstance(raw, dict):
        return None
    try:
        level = parse_level(raw.get("level", raw.get("status")))
    except ValidityError:
        return None
    return {
        "level": level,
        "status": LEVELS[level],
        "reason": str(raw.get("reason") or "").strip(),
        "by": str(raw.get("by") or "").strip(),
        "at": str(raw.get("at") or "").strip(),
    }


def _load_raw(session_dir) -> Dict[str, Any]:
    """The file as written, or a blank structure if there is none.

    Raises ValidityError if the file exists but cannot be understood --
    the caller is about to write, and writing over an unreadable log
    would silently erase its history.
    """
    path = validity_path(session_dir)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {"version": VERSION, "artifacts": {}}
    except OSError as e:
        raise ValidityError(f"cannot read {path}: {e}") from e
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValidityError(
            f"{path} is not valid YAML, so nebula will not write to it (that "
            f"could lose its history). Fix it by hand first: {e}") from e
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("artifacts", {}), dict):
        raise ValidityError(
            f"{path} is not in the expected format, so nebula will not write "
            f"to it (that could lose its history). Fix it by hand first.")
    raw.setdefault("version", VERSION)
    raw.setdefault("artifacts", {})
    return raw


def read_validity(session_dir) -> Dict[str, List[Dict[str, Any]]]:
    """Every artefact's validity history in this session, oldest first.

    Never raises: like annotations, a broken file must not stop a listing
    from showing the session. (Writes are strict -- see _load_raw.)
    """
    try:
        raw = _load_raw(session_dir)
    except ValidityError:
        return {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for name, entries in (raw.get("artifacts") or {}).items():
        if not isinstance(entries, list):
            continue
        cleaned = [e for e in (_clean_entry(x) for x in entries) if e]
        if cleaned:
            out[str(name)] = cleaned
    return out


def _write_raw(session_dir, raw: Dict[str, Any]) -> Path:
    path = validity_path(session_dir)
    payload = {"version": raw.get("version", VERSION),
               "artifacts": dict(sorted((raw.get("artifacts") or {}).items()))}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{VALIDITY_FILE}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(payload, f, sort_keys=False, allow_unicode=True,
                           default_flow_style=False, width=88)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


# ---------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------

def _normal() -> Dict[str, Any]:
    return {"level": NORMAL, "status": LEVELS[NORMAL],
            "reason": "", "by": "", "at": ""}


def history(session_dir, filename: str) -> List[Dict[str, Any]]:
    """One artefact's status changes, oldest first ([] if never changed)."""
    return list(read_validity(session_dir).get(filename) or [])


def current_from(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The status a history amounts to: its latest entry, else normal."""
    return dict(entries[-1]) if entries else _normal()


def current(session_dir, filename: str) -> Dict[str, Any]:
    """An artefact's current status: {level, status, reason, by, at}."""
    return current_from(history(session_dir, filename))


def statuses(session_dir) -> Dict[str, Dict[str, Any]]:
    """Current status of every artefact that has ever had one set.
    Artefacts missing from the result are normal."""
    return {name: current_from(entries)
            for name, entries in read_validity(session_dir).items()}


def tracked_files(session_dir) -> List[str]:
    """Artefact names with a validity history -- including any no longer
    present, which `check` reports."""
    return sorted(read_validity(session_dir))


# ---------------------------------------------------------------------
# changes
# ---------------------------------------------------------------------

def _default_user() -> str:
    try:
        from nebula.identity import get_user
        user = get_user()
        if user:
            return user
    except Exception:
        pass
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def set_validity(session_dir, filename: str, level, reason: str, *,
                 by: Optional[str] = None,
                 at: Optional[str] = None) -> Dict[str, Any]:
    """Record a new validity status for one artefact.

    The change is appended to the artefact's history; nothing earlier is
    altered. ``reason`` is required -- a status with no explanation is a
    warning nobody can act on.

    Returns the new current status.
    """
    if not filename or "/" in filename or filename in (".", ".."):
        raise ValidityError(f"not an artefact name: {filename!r}")
    lvl = parse_level(level)
    text = str(reason or "").strip()
    if not text:
        raise ValidityError(
            "a reason is required when changing validity status -- say what "
            "is wrong (or, when clearing it, why it is fine after all)")
    if not Path(session_dir).is_dir():
        raise ValidityError(f"no session at {session_dir}")

    raw = _load_raw(session_dir)
    log = raw["artifacts"].get(filename)
    if log is None:
        log = []
    elif not isinstance(log, list):
        raise ValidityError(
            f"{validity_path(session_dir)}: history for {filename!r} is not "
            f"a list, so nebula will not write to it. Fix it by hand first.")
    entry = {"level": lvl, "status": LEVELS[lvl], "reason": text,
             "by": by or _default_user(), "at": at or _now_iso()}
    log.append(entry)
    raw["artifacts"][filename] = log
    _write_raw(session_dir, raw)
    return dict(entry)


def rename_artifact(session_dir, old: str, new: str) -> bool:
    """Carry an artefact's history across a rename. The history belongs to
    the data, not the name -- losing it on rename would quietly turn a
    'critical' file back into a normal-looking one.

    Returns whether there was anything to move.
    """
    if not validity_path(session_dir).is_file():
        return False
    raw = _load_raw(session_dir)
    arts = raw["artifacts"]
    if old not in arts:
        return False
    moved = arts.pop(old)
    if new in arts and isinstance(arts[new], list) and isinstance(moved, list):
        # Something already tracked under the new name (an earlier file of
        # that name was deleted): keep both, in time order.
        moved = sorted(arts[new] + moved, key=lambda e: str((e or {}).get("at", "")))
    arts[new] = moved
    _write_raw(session_dir, raw)
    return True
