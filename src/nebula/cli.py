"""
nebula CLI.

<archive> below may be either a registered archive name (see `nebula archives`)
or a literal filesystem path -- the registry is checked first, and if
the argument isn't a registered name, it's treated as a raw path. This
lets ad hoc/unregistered directories still work from the terminal.

Usage:
    nebula rebuild <archive>
    nebula ls <archive> [--tag TAG] [--status open|closed|crashed] [--today]
    nebula show <archive> <run_id>
    nebula import <archive> <run_id> FILE... [--from NOTE] [--as NAME] [--move] [--reopen]
    nebula import-new <archive> FILE... [--tags a,b] [--description D] [--from NOTE] [--move]
    nebula reconcile <archive> [run_id]         # write sidecars for hand-added files
    nebula rm <archive> <run_id> <file> [--reason R] [--force]
    nebula replace <archive> <run_id> <file> <new_file> [--reason R] [--from NOTE]
    nebula rm-session <archive> <run_id> [--reason R] [--force]
    nebula reseal <archive> <run_id> <file>     # re-record checksum after an intended edit
    nebula asset import <archive> <file>...     # bring a mutable file under management
    nebula asset ls|show|path <archive> [id]
    nebula asset commit <archive> <id> [-m ...] # save the current bytes as a version
    nebula asset history|policy|scan <archive> <id>
    nebula check <archive> [--no-checksums]     # integrity report (fsck), with fix hints
    nebula validity <archive> <run_id> [file...] [--set LEVEL --reason R] [--all]
    nebula validity <archive> --search QUERY --set LEVEL [--reason R] [--yes]
    nebula hold <archive> <run_id> [DURATION]   # e.g. 2h; omit to hold until Ctrl-C
    nebula release <archive> <run_id>           # (alias: close) clear a hold
    nebula upstream <archive> <run_id> <filename>
    nebula downstream <archive> <run_id> <filename> [--also-search ARCHIVE ...]
    nebula stale <archive> [--hours N]
    nebula search <archive> [query...] [--fields F,F] [--date-from D] [--date-to D]
                             [--sources script|external|unrecorded ...] [--json]
    nebula view <archive> list|save|rm|run       # (alias: saved-search)
    nebula index <archive> [--rebuild]          # index status / freshness
    nebula seal <archive> <year> [--force]      # declare a year finished
    nebula unseal <archive> <year>
    nebula archives
    nebula register <name> <root> [--git-org ORG]
    nebula whoami [--set NAME]                  # your identity, for URIs
    nebula uri <archive> [<run_id> [<file>]]    # the citable nebula:// URI
    nebula uri <archive> --collection NAME | --asset ID
    nebula uri nebula://<user>/<archive>/...    # ...or resolve one to a path
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

from nebula.config import ASSET_POLICIES, OVERWRITE_POLICIES
from nebula import check as check_mod
from nebula import assets, config, graph, index, manual
from nebula._termui import color_enabled, err, hl, ok, paint, warn
from nebula.registry import get_registry
from nebula.sidecar import read_session_yaml
# Import from the submodule directly: `nebula.session` the *name* is the
# session() context manager (re-exported in __init__), so `import nebula
# .session as ...` would grab the function, not the module.
from nebula.session import (
    HOLD_FOREVER,
    _find_session_dir,
    _hold_value_active,
    hold as hold_session,
    parse_duration,
    release as release_session,
)

#: Shortcut tokens, resolved wherever an archive/run_id argument is
#: accepted (see _resolve_archive_cli and _resolve_reuse_session_shortcut):
#: A! means "the archive `nebula default` points at", S! means "the
#: session `nebula.session(archive, reuse=True)` would use" -- the most
#: recent open/today/held one. Case-insensitive; matched before any other
#: interpretation of the text.
DEFAULT_ARCHIVE_TOKEN = "A!"
REUSE_SESSION_TOKEN = "S!"

#: Colour conventions shared by every listing in the CLI and in `browse`:
#: cyan-bold for identifiers meant to be copy-pasted (URIs, run ids),
#: plain cyan for user tags, dim for incidental detail (hashes), and the
#: same open/closed/crashed/HELD colours session_select already uses --
#: reused here so a session looks the same whether it came from the
#: interactive picker or a plain `nebula ls`/`nebula show`.
_URI_STYLE = "cyan bold"
_RUNID_STYLE = "cyan bold"
_TAG_STYLE = "cyan"
#: Validity level -> terminal style. Normal gets none: no indicator at all.
_VALIDITY_STYLE = {1: "orange bold", 2: "red bold", 3: "red bold"}
_DIM_STYLE = "dim"
_STATUS_STYLE = {"open": "green bold", "closed": "dim", "crashed": "red"}
_HELD_STYLE = "yellow bold"


def _resolve_archive_cli(text: str):
    """Lenient resolution for CLI use: try the registry first (so
    `nebula ls postdoc` works), fall back to treating the argument as a
    literal filesystem path (so `nebula ls /some/scratch/dir` also works
    for ad hoc/unregistered archives). Returns (root: Path, name: str).

    Every caller goes on to read from (or write into) `root` as an
    existing archive directory, so an argument that is neither a
    registered nickname nor a directory that exists is a mistake worth
    catching here -- with a message that names the problem -- rather than
    letting it surface many frames down as a raw sqlite/OSError traceback
    the next time something tries to open a database file under a
    directory that was never created.

    Deliberately does NOT require an archive.yaml: an ad hoc archive
    created purely through the Python API (nebula.new()/session(), no
    'nebula init') never gets one, and is a supported, tested way to use
    an archive -- see session.new()'s own warn-don't-raise handling of
    exactly that case. This check only rules out "there is nothing here
    at all," which is a different problem.
    """
    from nebula import uris

    if (text or "").strip().upper() == DEFAULT_ARCHIVE_TOKEN.upper():
        default = get_registry().default_nickname()
        if not default:
            err(f"no default archive set -- `nebula default <archive>` to "
                f"pick what {DEFAULT_ARCHIVE_TOKEN} means")
            sys.exit(1)
        text = default

    if uris.is_uri(text):
        # A full URI is a legal way to name an archive anywhere a nickname
        # is: it is the spelling a colleague would have sent you, and
        # making the user translate it back into whatever this machine
        # happens to file it under is exactly the friction the registry
        # exists to remove. Anything after the archive segment is ignored
        # here -- callers that can use it (show) parse it themselves.
        try:
            root, ref = uris.resolve(text)
        except uris.UriError as e:
            err(str(e))
            sys.exit(1)
        return root, ref.archive

    registry = get_registry()
    # Any name the archive answers to, not just the registry's own key:
    # `nebula archives` prints the name each archive *declares*, so that is
    # the one people have in front of them when they type a command.
    try:
        cfg = registry.resolve_one(text)
        return cfg.root, cfg.nickname
    except KeyError as e:
        # Ambiguous is a different problem from unknown, and only the
        # second has "...or it is a path" as a sensible next guess.
        if "names" in str(e) and "different archives" in str(e):
            err(str(e).strip("\"'"))
            sys.exit(1)

    path = Path(text)
    if not path.is_dir():
        err(f"{text!r} is not a registered archive, and {path} does not "
            f"exist as a directory either. Known archives: "
            f"{_known_archive_names(registry) or '(none registered)'} -- see "
            f"{registry.path}.")
        sys.exit(1)
    return path, "local"


def _known_archive_names(registry) -> list:
    """Every name a command would accept, for an error message. Listing the
    registry's keys alone is what made "unknown archive 'intake_name'.
    Known archives: ['nebula_reg_name']" possible."""
    names = set()
    for nickname, cfg in registry.all().items():
        names.add(nickname)
        if cfg.declared_name:
            names.add(cfg.declared_name)
    return sorted(names)


def cmd_rebuild(args):
    root, _ = _resolve_archive_cli(args.archive)
    path = index.rebuild(root)
    st = index.status(root)
    print(f"rebuilt index at {path} ({st['sessions']} session(s))")


def cmd_index(args):
    """Index status, and the freshness sweep on demand."""
    root, _ = _resolve_archive_cli(args.archive)
    if args.rebuild:
        cmd_rebuild(args)
        return
    before = index.status(root)
    if not before["exists"]:
        print("no index yet (any read will build one; or run `nebula rebuild`)")
        return
    swept = index.ensure_fresh(root)
    st = index.status(root)
    print(f"index:     {st['path']}")
    print(f"  built:      {st['built'] or '-'}")
    print(f"  sessions:   {st['sessions']}")
    print(f"  size:       {st['size']} bytes")
    print(f"  schema:     v{st['schema_version'] or '?'} "
          f"(current v{st['current_schema']})")
    if swept.get("rebuilt"):
        print(f"  swept:      full rebuild -- {swept.get('reason')}")
    else:
        print(f"  swept:      {swept['checked_sessions']} session(s) checked, "
              f"{swept['added']} added, {swept['updated']} updated, "
              f"{swept['removed']} removed")
        if swept["skipped_years"]:
            print(f"  skipped:    {', '.join(swept['skipped_years'])} (sealed)")
    for seal in st["sealed_years"]:
        print(f"  sealed:     {seal['year']}  {seal['sessions']} session(s)  "
              f"{(seal['digest'] or '')[:12]}  {seal['sealed']}")


def cmd_seal(args):
    """Declare a year finished so freshness sweeps can skip it."""
    root, _ = _resolve_archive_cli(args.archive)
    try:
        path = index.seal_year(root, args.year, force=args.force)
    except index.IndexError_ as e:
        err(str(e))
        sys.exit(1)
    seal = index.read_seal(root, args.year) or {}
    print(f"sealed {args.year}: {seal.get('sessions')} session(s), "
          f"digest {(seal.get('digest') or '')[:12]}")
    print(f"  {path}")
    print("  freshness sweeps will now skip this year; "
          "`nebula check` still verifies it")


def cmd_unseal(args):
    root, _ = _resolve_archive_cli(args.archive)
    if index.unseal_year(root, args.year):
        print(f"unsealed {args.year}; it will be swept normally again")
    else:
        print(f"{args.year} was not sealed")


def cmd_ls(args):
    root, _ = _resolve_archive_cli(args.archive)
    conn = index.open_fresh(root)
    query = "SELECT run_id, created, status, tags, description, hold_until FROM sessions"
    clauses = []
    params = []
    if args.status:
        clauses.append("status = ?")
        params.append(args.status)
    if args.today:
        clauses.append("substr(created, 1, 10) = ?")
        params.append(datetime.date.today().isoformat())
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created"
    rows = conn.execute(query, params).fetchall()
    conn.close()

    color = color_enabled(sys.stdout)
    for row in rows:
        tags = json.loads(row["tags"])
        if args.tag and args.tag not in tags:
            continue
        tag_str = ",".join(tags) if tags else "-"
        status_padded = f"{row['status']:7}"
        tag_padded = f"{tag_str:20}"
        tag_style = _TAG_STYLE if tags else _DIM_STYLE
        held = paint("  HELD", _HELD_STYLE, color) if _hold_value_active(row["hold_until"]) else ""
        print(f"{paint(row['run_id'], _RUNID_STYLE, color)}  {row['created']}  "
              f"[{paint(status_padded, _STATUS_STYLE.get(row['status'], ''), color)}]  "
              f"{paint(tag_padded, tag_style, color)}  {row['description']}{held}")


def _print_artifact_row(root, run_id, session_dir, a, conn, *,
                         uri=False, tags=False, long=False, comment=False,
                         indent="    ", number=None):
    """Print one artifact line from a `show`/`browse` listing, plus
    whichever of its URI / tags / sha256+size / comment the caller asked
    for.

    `a` is a row from the `artifacts` table (or anything with the same
    keys: filename, repo, commit_hash, dirty, entry_point, source,
    origin, sha256); `conn` is the already-open index connection, reused
    for the derived_from lookup so callers don't reopen it per artifact.
    `number`, when given (browse's numbered listings), replaces the plain
    "-" bullet with "<N>." so the line can be referred back to by number.
    `tags=True` already prints a comment alongside the tags (it always
    has); `comment=True` is for wanting the comment without the tags.
    """
    color = color_enabled(sys.stdout)
    if a["source"] == "external":
        # No git commit to show -- report where it actually came from.
        prov = f"external: {a['origin'] or '(no origin recorded)'}"
    else:
        dirty_flag = " (dirty)" if a["dirty"] else ""
        commit_short = (a["commit_hash"] or "")[:8]
        prov = f"{a['repo'] or '-'}@{commit_short or '-'}{dirty_flag}"
    from nebula import validity

    flag = validity.current(session_dir, a["filename"])
    name_padded = f"{a['filename']:30}"
    bullet = paint(f"{number:>3}.", _DIM_STYLE, color) if number is not None else "  -"
    name_style = _VALIDITY_STYLE.get(flag["level"], "bold")
    badge = _validity_badge(flag["level"], color)
    print(f"{indent}{bullet} {paint(name_padded, name_style, color)} "
          f"{badge + ' ' if badge else ''}{prov}")
    if flag["level"]:
        print(f"{indent}    {paint('validity:', name_style, color)} {flag['reason']}"
              + paint(f"  ({flag['by'] or '?'}, {flag['at'] or '?'})", _DIM_STYLE, color))

    derived = conn.execute(
        "SELECT ref_user, ref_archive, ref_archive_id, ref_session, "
        "ref_file FROM derived_from WHERE run_id = ? AND filename = ?",
        (run_id, a["filename"]),
    ).fetchall()
    for d in derived:
        print(f"{indent}    <- {_fmt_ref_row(d)}")

    if uri:
        from nebula import uris

        try:
            info = uris.describe(root, session=run_id, file=a["filename"])
            print(f"{indent}    uri: {paint(info.uri, _URI_STYLE, color)}")
        except uris.UriError as e:
            print(f"{indent}    uri: (unavailable: {e})")

    if tags or comment:
        from nebula import annotations

        note = annotations.get(session_dir, a["filename"])
        if tags:
            if note["tags"]:
                tag_list = ", ".join(paint(t, _TAG_STYLE, color) for t in note["tags"])
            else:
                tag_list = paint("-", _DIM_STYLE, color)
            print(f"{indent}    tags: {tag_list}")
        if note.get("comment"):
            print(f"{indent}    comment: {note['comment']}")
        elif comment and not tags:
            print(f"{indent}    comment: {paint('-', _DIM_STYLE, color)}")

    if long:
        sha = (a["sha256"] or "-")
        sha_short = sha if sha == "-" else sha[:16] + "..."
        size = "-"
        path = Path(session_dir) / a["filename"]
        if path.is_file():
            size = _fmt_bytes(path.stat().st_size)
        print(f"{indent}    sha256: {paint(sha_short, _DIM_STYLE, color)}   size: {size}")
        if a["entry_point"]:
            print(f"{indent}    entry_point: {a['entry_point']}")


def cmd_show(args):
    root, _ = _resolve_archive_cli(args.archive)
    run_id = _run_id_from_target(args.archive, args.run_id)
    if run_id is None:
        err("no session given: pass a run id, or a URI that names one "
            "(nebula://<user>/<archive>/S-26-0012)")
        sys.exit(1)
    args.run_id = run_id
    conn = index.open_fresh(root)
    session_row = conn.execute(
        "SELECT * FROM sessions WHERE run_id = ?", (run_id,)
    ).fetchone()
    if session_row is None:
        err(f"no session {run_id!r} in index")
        sys.exit(1)

    color = color_enabled(sys.stdout)
    status = session_row["status"]
    print(f"{paint(session_row['run_id'], _RUNID_STYLE, color)}  "
          f"[{paint(status, _STATUS_STYLE.get(status, ''), color)}]")
    print(f"  created:     {session_row['created']}")
    row_tags = json.loads(session_row["tags"])
    tags_str = ", ".join(paint(t, _TAG_STYLE, color) for t in row_tags) \
        if row_tags else paint("-", _DIM_STYLE, color)
    print(f"  tags:        {tags_str}")
    print(f"  description: {session_row['description']}")
    print(f"  path:        {index.session_path(root, session_row)}")
    hold_until = session_row["hold_until"]
    if hold_until:
        active = _hold_value_active(hold_until)
        when = "indefinite" if hold_until == HOLD_FOREVER else hold_until
        state = "active" if active else "expired"
        print(f"  hold:        {when} ({state})")

    related = conn.execute(
        "SELECT ref_user, ref_archive, ref_archive_id, ref_session, ref_file "
        "FROM related_runs WHERE run_id = ?",
        (args.run_id,),
    ).fetchall()
    if related:
        print("  related_runs:")
        for r in related:
            print(f"    - {_fmt_ref_row(r)}")

    artifacts = conn.execute(
        "SELECT filename, repo, commit_hash, dirty, entry_point, source, "
        "origin, sha256 FROM artifacts WHERE run_id = ? ORDER BY filename",
        (args.run_id,),
    ).fetchall()
    print("  artifacts:")
    session_dir = index.session_path(root, session_row)
    for a in artifacts:
        _print_artifact_row(root, args.run_id, session_dir, a, conn,
                            uri=args.uri, tags=args.tags, long=args.long,
                            comment=args.comment)

    history = json.loads(session_row["history"] or "[]")
    if history:
        print("  history:")
        for h in history:
            note = f" -- {h['note']}" if h.get("note") else ""
            by = f" by {h['by']}" if h.get("by") else ""
            print(f"    - {h.get('at', '?')}  {h.get('action')} {h.get('file') or ''}"
                  f"{by}{note}")
    conn.close()


# ---------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------

def cmd_browse(args):
    from nebula import browse

    start_archive = args.archive
    start_run_id = args.run_id
    if start_archive:
        # Same lenient resolution every other command uses, so a mistyped
        # nickname is reported the same way (known archives listed) rather
        # than the REPL silently landing at the global root.
        _resolve_archive_cli(start_archive)
    browse.run_browse(start_archive=start_archive, start_run_id=start_run_id)


def _fmt_bytes(n) -> str:
    if n is None:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return str(n)


def _asset_id_arg(text: str) -> str:
    """argparse type for asset ids. Accepts a bare number for the current
    year, mirroring `nebula show arc 12` for sessions -- the id is opaque
    but its shape is not, and typing the whole thing is friction the
    session commands already decided not to impose."""
    raw = (text or "").strip()
    if assets.is_asset_id(raw):
        return raw
    if raw.isdigit():
        year2 = datetime.datetime.now().year % 100
        return assets.format_asset_id(year2, int(raw))
    raise argparse.ArgumentTypeError(
        f"not an asset id: {text!r} (expected AF-26-0017, or 0017 for the "
        f"current year)")


def cmd_asset_import(args):
    root, _ = _resolve_archive_cli(args.archive)
    settings = config.read_settings(root, apply_env=False)
    try:
        for f in args.files:
            size = Path(f).stat().st_size
            meta = assets.import_asset(
                root, f, name=args.dest_name, policy=args.policy,
                derived_from=args.derived_from, origin=args.origin,
                move=args.move,
            )
            resolved = meta.effective_policy(settings)
            # Say which policy it landed on and why, so the size ladder is
            # something the user learns rather than something that happens
            # to them.
            why = f"auto -> {resolved}, {_fmt_bytes(size)}" if args.policy is None \
                else resolved
            print(f"{meta.id}  {meta.name}  [{why}]")
    except (assets.AssetError, OSError, ValueError) as e:
        err(f"error: {e}")
        sys.exit(1)


def cmd_asset_ls(args):
    root, _ = _resolve_archive_cli(args.archive)
    settings = config.read_settings(root, apply_env=False)
    rows = []
    for asset_id in assets.list_assets(root):
        try:
            meta = assets.read_asset(root, asset_id)
        except assets.AssetError:
            continue
        policy = meta.effective_policy(settings)
        if args.policy and policy != args.policy:
            continue
        rows.append((meta, policy))

    if args.sort == "name":
        rows.sort(key=lambda r: (r[0].name or "").lower())
    elif args.sort == "size":
        rows.sort(key=lambda r: r[0].size or 0, reverse=True)
    else:
        # Recency is the default because assets are re-used, not
        # discovered: what you touched last is usually what you want.
        rows.sort(key=lambda r: r[0].scanned_at or r[0].created, reverse=True)

    if not rows:
        print("no assets")
        return
    for meta, policy in rows:
        kept = sum(1 for s in meta.snapshots if not s.pending_gc)
        marker = "*" if meta.policy == "auto" else ""
        print(f"{meta.id}  {(meta.name or '?'):40.40} "
              f"{_fmt_bytes(meta.size):>9}  {policy + marker:14} {kept} snap")
    print(f"\n{len(rows)} asset(s)   (* = auto, resolved from size)",
          file=sys.stderr)


def cmd_asset_show(args):
    root, _ = _resolve_archive_cli(args.archive)
    settings = config.read_settings(root, apply_env=False)
    try:
        meta = assets.read_asset(root, args.asset_id)
    except assets.AssetError as e:
        err(f"error: {e}")
        sys.exit(1)

    path = assets.live_file(root, meta.id)
    print(f"{meta.id}  {meta.name}")
    print(f"  path:     {path or '(missing on disk)'}")
    print(f"  size:     {_fmt_bytes(meta.size)}")
    print(f"  sha256:   {(meta.sha256 or '-')[:16]}...")
    print(f"  created:  {meta.created}"
          + (f" by {meta.imported_by}" if meta.imported_by else ""))
    declared = meta.policy or assets.AUTO_ASSET_POLICY
    resolved = meta.effective_policy(settings)
    print(f"  policy:   {declared}"
          + (f" -> {resolved}" if declared == "auto" else ""))
    if resolved == "periodic":
        print(f"  period:   every {meta.effective_period_days(settings)} day(s)")
    for label, val, dflt in (
        ("max snaps", meta.max_snapshots, settings.asset_max_snapshots),
        ("max bytes", meta.max_snapshot_bytes, settings.asset_max_snapshot_bytes),
    ):
        shown = val if val is not None else dflt
        if shown:
            src = "" if val is not None else " (archive default)"
            print(f"  {label}: {shown}{src}")
    if meta.origin:
        print(f"  origin:   {meta.origin}")
    for ref in meta.derived_from:
        print(f"  <- {_fmt_ref_row_dict(ref)}")
    if meta.renames:
        print("  renames:")
        for r in meta.renames:
            print(f"    - {r.get('at', '?')}  {r.get('from')} -> {r.get('to')}")
    kept = sum(1 for s in meta.snapshots if not s.pending_gc)
    print(f"  snapshots: {len(meta.snapshots)} ({kept} retained)")


def _fmt_ref_row_dict(d) -> str:
    return _fmt_ref_parts(d.get("user"), d.get("archive"), d.get("session"),
                          d.get("file"), d.get("archive_id"))


def cmd_asset_commit(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        snap = assets.commit(root, args.asset_id, note=args.note,
                             force=args.force)
    except assets.AssetError as e:
        err(f"error: {e}")
        sys.exit(1)
    if snap is None:
        print("no change since the last snapshot -- nothing committed")
        return
    # Print the full sha: the stated use is quoting it in notes alongside
    # the filename, and a truncated hash is not quotable.
    print(f"committed {args.asset_id} @ {snap.sha256}")


def cmd_asset_history(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        snaps = assets.history(root, args.asset_id)
    except assets.AssetError as e:
        err(f"error: {e}")
        sys.exit(1)
    if not snaps:
        print("no snapshots")
        return
    for s in snaps:
        flag = " (evicted, pending gc)" if s.pending_gc else ""
        by = f" by {s.by}" if s.by else ""
        note = f" -- {s.note}" if s.note else ""
        print(f"{s.at}  {s.sha256[:12]}  {_fmt_bytes(s.bytes):>9}  "
              f"{s.trigger}{by}{note}{flag}")


def cmd_asset_policy(args):
    root, _ = _resolve_archive_cli(args.archive)
    settings = config.read_settings(root, apply_env=False)
    try:
        meta = assets.set_policy(
            root, args.asset_id, args.policy,
            period_days=args.period_days,
            max_snapshots=args.max_snapshots,
            max_snapshot_bytes=args.max_snapshot_bytes,
        )
    except assets.AssetError as e:
        err(f"error: {e}")
        sys.exit(1)
    resolved = meta.effective_policy(settings)
    declared = meta.policy or assets.AUTO_ASSET_POLICY
    print(f"{meta.id} policy: {declared}"
          + (f" -> {resolved}" if declared == "auto" else ""))


def cmd_asset_scan(args):
    root, _ = _resolve_archive_cli(args.archive)
    ids = [args.asset_id] if args.asset_id else assets.list_assets(root)
    changed = 0
    for asset_id in ids:
        try:
            state = assets.scan(root, asset_id)
        except assets.AssetError as e:
            err(f"error: {e}")
            continue
        if state["missing"]:
            print(f"{asset_id}: file missing on disk")
            changed += 1
        elif state["renamed"]:
            old, new = state["renamed"]
            print(f"{asset_id}: renamed {old} -> {new}")
            changed += 1
        elif state["changed"]:
            print(f"{asset_id}: edited ({state['sha256'][:12]})")
            changed += 1
    print(f"scanned {len(ids)} asset(s), {changed} changed", file=sys.stderr)


def cmd_asset_path(args):
    """Print the asset's path and nothing else, so it composes:
    `open $(nebula asset path arc 17)`. The storage layout is opaque by
    design, which makes this the supported way to open one by hand."""
    root, _ = _resolve_archive_cli(args.archive)
    path = assets.live_file(root, args.asset_id)
    if path is None:
        err(f"{args.asset_id} has no file on disk")
        sys.exit(1)
    print(path)


def _fmt_ref_row(row) -> str:
    return _fmt_ref_parts(row["ref_user"], row["ref_archive"],
                          row["ref_session"], row["ref_file"],
                          row["ref_archive_id"])


def _fmt_ref_parts(user, archive, session, file, archive_id=None) -> str:
    """One spelling for a stored ref, whichever table it came out of.

    Built as a real ref in the current grammar, so a line in a provenance
    dump can be copied straight back into a `derived_from`. Placeholders
    stand in for the parts the ref deliberately left implicit -- "(same
    session)" says *what was unsaid*, which is what a person reading the
    dump needs to know, and is why this is not simply `format_ref`.
    """
    from nebula.refs import Ref, format_ref

    ref = Ref(user=user, archive=archive, archive_id=archive_id,
              session=session or "(same session)",
              file=file or "(whole session)")
    try:
        return format_ref(ref)
    except ValueError:
        # Nothing nameable -- a row with neither a session nor a file. Say
        # so rather than raising in the middle of printing a session.
        return "(empty ref)"


def cmd_import(args):
    root, _ = _resolve_archive_cli(args.archive)
    if args.dest_name and len(args.files) != 1:
        err("--as can only be used with a single file")
        sys.exit(1)
    try:
        for f in args.files:
            dest = manual.import_file(
                root, args.run_id, f,
                dest_name=args.dest_name, origin=args.origin,
                derived_from=args.derived_from, move=args.move,
                allow_frozen=args.reopen,
            )
            print(f"imported {f} -> {dest}")
    except (FileNotFoundError, FileExistsError, RuntimeError) as e:
        err(f"error: {e}")
        sys.exit(1)
    index.rebuild(root)


def cmd_import_new(args):
    root, _ = _resolve_archive_cli(args.archive)
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    try:
        s = manual.import_new(
            root, args.files, tags=tags, description=args.description,
            origin=args.origin, move=args.move,
        )
    except (FileNotFoundError, FileExistsError) as e:
        err(f"error: {e}")
        sys.exit(1)
    print(f"created {s.id} with {len(args.files)} file(s) at {s.path}")
    index.rebuild(root)


def cmd_reconcile(args):
    root, _ = _resolve_archive_cli(args.archive)
    orphans = manual.find_orphan_files(root, args.run_id)
    if not orphans:
        print("no orphan files -- everything has a sidecar")
        return
    print(f"found {len(orphans)} file(s) without a sidecar:")
    for p in orphans:
        print(f"  {p}")
    choice = input(
        "\n(A) auto-stub all, (B) fill in each manually, (C) cancel? "
    ).strip().lower()

    if choice == "a":
        for p in orphans:
            manual.adopt_file(p, origin="reconciled: found without sidecar")
            print(f"  stubbed {p.name}")
    elif choice == "b":
        for p in orphans:
            print(f"\n{p}")
            origin = input("  origin / notes (where did this come from?): ").strip()
            df = input("  derived from (comma-separated refs, optional): ").strip()
            derived = [x.strip() for x in df.split(",") if x.strip()]
            manual.adopt_file(p, origin=origin or None, derived_from=derived)
            print(f"  wrote sidecar for {p.name}")
    else:
        print("cancelled")
        return
    index.rebuild(root)


def cmd_rm(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        trashed = manual.delete_file(
            root, args.run_id, args.file,
            reason=args.reason, force=args.force,
        )
    except (FileNotFoundError, RuntimeError) as e:
        err(f"error: {e}")
        sys.exit(1)
    print(f"deleted {args.file} (moved to {trashed})")
    index.rebuild(root)


def cmd_replace(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        dest = manual.replace_file(
            root, args.run_id, args.file, args.new_file,
            reason=args.reason, origin=args.origin, move=args.move,
        )
    except (FileNotFoundError, RuntimeError) as e:
        err(f"error: {e}")
        sys.exit(1)
    print(f"replaced {args.file} (old version in {dest.parent / manual.TRASH_DIRNAME})")
    index.rebuild(root)


def cmd_rm_session(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        trashed = manual.delete_session(
            root, args.run_id, reason=args.reason, force=args.force,
        )
    except (FileNotFoundError, RuntimeError) as e:
        err(f"error: {e}")
        sys.exit(1)
    print(f"deleted session {args.run_id} (moved to {trashed})")
    index.rebuild(root)


def cmd_reseal(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        new_sha = manual.reseal(root, args.run_id, args.file)
    except FileNotFoundError as e:
        err(f"error: {e}")
        sys.exit(1)
    print(f"resealed {args.file} -> sha256 {new_sha[:12]}...")
    index.rebuild(root)


def cmd_check(args):
    root, _ = _resolve_archive_cli(args.archive)
    # Pass the archive as the user typed it so suggested fixes are copy-pasteable.
    issues = check_mod.check(root, verify_checksums=not args.no_checksums,
                             archive_label=args.archive)
    if not issues:
        ok("ok -- no integrity problems found")
        return
    for issue in issues:
        enabled = color_enabled(sys.stdout)
        style = "bold red" if issue.severity == "error" else "orange"
        print(paint(str(issue), style, enabled))
        if issue.fix:
            print(f"    fix: {issue.fix}")
    errors = [i for i in issues if i.severity == "error"]
    info = len(issues) - len(errors)
    summary = f"\n{len(errors)} error(s), {info} info"
    (err if errors else warn)(summary)
    if errors:
        sys.exit(1)


def _run_id_arg(text: str) -> str:
    """argparse type for session ids: accepts the canonical S-<yy>-<nnnn>,
    a bare number for the current year (so `nebula show arc 12` works), or
    the S! shortcut.

    The prefix a bare number expands to, and what S! actually means,
    depend on the archive, which argparse cannot see here -- so both pass
    through provisionally and the real resolution happens once the
    archive is known (see _run_id_for and _resolve_reuse_session_shortcut)."""
    from nebula.session import resolve_run_id

    if (text or "").strip().upper() == REUSE_SESSION_TOKEN:
        return REUSE_SESSION_TOKEN
    try:
        return resolve_run_id(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def _run_id_for(root, text: str) -> str:
    """Re-resolve a session id against the archive it belongs to, so a bare
    number typed at an intake archive becomes I-26-0012 rather than S-."""
    from nebula.config import read_settings
    from nebula.session import resolve_run_id

    try:
        return resolve_run_id(text, prefix=read_settings(root, apply_env=False).prefix)
    except ValueError:
        return text


def _run_id_from_target(target: str, run_id):
    """The session a command should act on, given both spellings.

    An explicit run id always wins -- `nebula show nebula://.../S-26-0001
    S-26-0002` is a contradiction the user should see resolved the way they
    typed it last, not silently one way or the other. Otherwise a URI that
    names a session supplies it, which is what makes a pasted URI a
    complete command rather than half of one.
    """
    from nebula import uris

    if run_id:
        return run_id
    if uris.is_uri(target):
        try:
            return uris.resolve(target)[1].session
        except uris.UriError:
            return None
    return None


def _archive_name_arg(text: str) -> str:
    """argparse type for a new archive's name. Checked here so a name that
    could never appear in a URI fails while the user is still looking at
    the command, rather than after an archive has been created."""
    from nebula.config import ConfigError, clean_archive_name

    try:
        return clean_archive_name(text)
    except ConfigError as e:
        raise argparse.ArgumentTypeError(str(e))


def _bool_arg(text: str) -> bool:
    val = text.strip().lower()
    if val in ("true", "yes", "on", "1"):
        return True
    if val in ("false", "no", "off", "0"):
        return False
    raise argparse.ArgumentTypeError(f"expected true or false, got {text!r}")


def cmd_config(args):
    """Show or edit an archive's settings (<archive>/archive.yaml)."""
    from nebula import config as config_mod

    root, _ = _resolve_archive_cli(args.archive)
    path = config_mod.config_path(root)
    changes = {
        "capture_code": args.capture_code,
        "code_max_file_bytes": args.max_file_bytes,
        "on_overwrite": args.on_overwrite,
        "auto_index": args.auto_index,
        "name": args.name,
    }
    changes = {k: v for k, v in changes.items() if v is not None}

    if "name" in changes:
        # Renaming is now safe, and this says why in the one place someone
        # is about to do it: refs resolve by the archive's id, so they keep
        # working and only *display* the old label until something rewrites
        # them. An archive with no id has nothing to fall back on, so say
        # that instead of implying a guarantee it does not have.
        ident = config_mod.ensure_archive_id(root)
        if ident:
            print(f"renaming to {changes['name']!r}; refs resolve by the "
                  f"archive's id (~{ident}), so existing ones keep working")
        else:
            warn(f"warning: this archive has no id, so refs into it resolve "
                 f"by name -- renaming it will break every ref already "
                 f"written. Register it first to have one minted.")

    if changes:
        if not root.is_dir():
            err(f"no archive at {root}")
            sys.exit(1)
        # Read the file's own values, not the env-overridden ones, so a
        # temporary NEBULA_CAPTURE_CODE never gets written into the archive.
        settings = config_mod.read_settings(root, apply_env=False)
        for key, value in changes.items():
            setattr(settings, key, value)
        config_mod.write_settings(root, settings)
        print(f"wrote {path}")

    on_disk = config_mod.read_settings(root, apply_env=False)
    effective = config_mod.read_settings(root)
    print(f"{path}{'' if path.exists() else '  (not present -- using defaults)'}")
    for key in ("name", "id", "on_overwrite", "capture_code",
                "code_max_file_bytes", "auto_index"):
        print(f"  {key}: {getattr(on_disk, key) or '(unset)'}")

    override = config_mod.env_override()
    if override is not None and override != on_disk.capture_code:
        print(f"\nnote: {config_mod.CAPTURE_ENV} is set in this environment, so "
              f"capture_code is currently {effective.capture_code} regardless of the file")


def cmd_annotate(args):
    """Show or edit the mutable user tags/comment on a session or file."""
    from nebula import annotations
    from nebula.session import _find_session_dir

    root, _ = _resolve_archive_cli(args.archive)
    try:
        session_dir = _find_session_dir(root, args.run_id)
    except FileNotFoundError as e:
        err(str(e))
        sys.exit(1)

    target = args.file
    changed = False
    try:
        if args.set_tags is not None:
            annotations.set_annotation(session_dir, target,
                                       tags=annotations.split_tags(args.set_tags))
            changed = True
        if args.add_tags:
            annotations.add_tags(session_dir, target,
                                 annotations.split_tags(args.add_tags))
            changed = True
        if args.rm_tags:
            annotations.remove_tags(session_dir, target,
                                    annotations.split_tags(args.rm_tags))
            changed = True
        if args.comment is not None:
            annotations.set_annotation(session_dir, target, comment=args.comment)
            changed = True
    except annotations.TagError as e:
        err(f"bad tag: {e}")
        sys.exit(1)

    got = annotations.get(session_dir, target)
    color = color_enabled(sys.stdout)
    where = f"{args.run_id}/{target}" if target else args.run_id
    print(f"{where}{'  (updated)' if changed else ''}")
    tags_str = ", ".join(paint(t, _TAG_STYLE, color) for t in got["tags"]) \
        if got["tags"] else "(none)"
    print(f"  user tags: {tags_str}")
    if got["comment"]:
        print("  comment:")
        for line in got["comment"].splitlines():
            print(f"    {line}")
    else:
        print("  comment: (none)")


def _validity_badge(level: int, color: bool) -> str:
    """`[WARNING]`-style badge for a non-normal status; "" for normal."""
    from nebula import validity

    if not level:
        return ""
    return paint(f"[{validity.level_name(level).upper()}]",
                 _VALIDITY_STYLE.get(level, ""), color)


def _validity_name(name: str, level: int, color: bool) -> str:
    """A filename coloured by validity (unchanged for normal)."""
    return paint(name, _VALIDITY_STYLE.get(level, ""), color) if level else name


def _print_validity_history(label: str, entries, color: bool) -> None:
    from nebula import validity

    cur = validity.current_from(entries)
    badge = _validity_badge(cur["level"], color) or paint("normal", "green", color)
    print(f"{_validity_name(label, cur['level'], color)}  {badge}")
    if not entries:
        print(paint("    (no status changes recorded)", _DIM_STYLE, color))
        return
    for e in entries:
        name = paint(f"{e['status']:<8}", _VALIDITY_STYLE.get(e["level"], "green"), color)
        who = paint(f"{e['at'] or '?'}  {e['by'] or '?'}", _DIM_STYLE, color)
        print(f"    {who}  {name}  {e['reason']}")


def cmd_validity(args):
    """Show or change the validity status (normal/warning/error/critical) of
    one or more artefacts. Changes are appended to a history that is never
    rewritten, and each one needs a reason."""
    from nebula import validity
    from nebula._termui import is_interactive
    from nebula.session import _find_session_dir

    color = color_enabled(sys.stdout)
    root, _ = _resolve_archive_cli(args.archive)

    if args.level is not None:
        try:
            level = validity.parse_level(args.level)
        except validity.ValidityError as e:
            err(str(e))
            sys.exit(2)

    # -- collect targets: [(session_dir, run_id, filename), ...]
    targets = []
    if args.search is not None:
        if args.run_id or args.files or args.all:
            err("--search picks its own files; drop the session id / file names / --all")
            sys.exit(2)
        from nebula.navigator import model

        try:
            res = model.search_items(args.archive, args.search, limit=100000)
        except model.SearchSyntaxError as e:
            err(f"bad query: {e}")
            sys.exit(1)
        for h in res["items"]:
            targets.append((Path(h["session_path"]), h["run_id"], h["item"].name))
        if not targets:
            print("no matches")
            return
    else:
        if not args.run_id:
            err("give a session id (and optionally file names), or --search QUERY")
            sys.exit(2)
        run_id = _run_id_for(root, args.run_id)
        try:
            session_dir = _find_session_dir(root, run_id)
        except FileNotFoundError as e:
            err(str(e))
            sys.exit(1)
        from nebula.navigator.model import list_items

        present = [it.name for it in list_items(session_dir) if it.has_artifact]
        if args.all:
            if args.files:
                err("--all already means every file in the session; drop the file names")
                sys.exit(2)
            names = present
        elif args.files:
            names = list(dict.fromkeys(args.files))
            missing = [n for n in names if n not in present
                       and n not in validity.tracked_files(session_dir)]
            if missing:
                err(f"not in {run_id}: {', '.join(missing)}")
                sys.exit(1)
        elif args.level is not None:
            err("name the file(s) to change, or pass --all for every file in the session")
            sys.exit(2)
        else:
            # Show mode with no files: everything in the session that has
            # ever been flagged.
            names = validity.tracked_files(session_dir)
            if not names:
                print(f"{run_id}: no validity changes recorded -- every file is normal")
                return
        targets = [(session_dir, run_id, n) for n in names]

    # -- show
    if args.level is None:
        for session_dir, run_id, name in targets:
            _print_validity_history(f"{run_id}/{name}",
                                    validity.history(session_dir, name), color)
        return

    # -- change
    reason = (args.reason or "").strip()
    many = len(targets) > 1
    if many or args.search is not None:
        print(f"setting {_validity_badge(level, color) or 'normal'} on "
              f"{len(targets)} file(s):")
        for sdir, run_id, name in targets[:50]:
            cur = validity.current(sdir, name)["level"]
            print(f"    {_validity_name(f'{run_id}/{name}', cur, color)}"
                  f"  {_validity_badge(cur, color)}")
        if len(targets) > 50:
            print(f"    ... and {len(targets) - 50} more")
    if not reason:
        if not is_interactive():
            err("a reason is required: pass --reason \"...\"")
            sys.exit(2)
        print(paint(f"why is this {validity.level_name(level)}? "
                    f"({validity.DESCRIPTIONS[level]})", _DIM_STYLE, color))
        try:
            reason = input("reason: ").strip()
        except EOFError:
            reason = ""
        if not reason:
            err("no reason given -- nothing changed")
            sys.exit(1)
    if (many or args.search is not None) and not args.yes:
        if not is_interactive():
            err("changing several files at once needs --yes when not run interactively")
            sys.exit(2)
        try:
            answer = input(f"apply to {len(targets)} file(s)? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("nothing changed")
            return

    failed = 0
    for session_dir, run_id, name in targets:
        try:
            validity.set_validity(session_dir, name, level, reason)
        except (validity.ValidityError, OSError) as e:
            failed += 1
            err(f"{run_id}/{name}: {e}")
            continue
        print(f"{_validity_name(f'{run_id}/{name}', level, color)}  "
              f"{_validity_badge(level, color) or paint('normal', 'green', color)}")
    if failed:
        err(f"{failed} of {len(targets)} file(s) could not be changed")
        sys.exit(1)


def cmd_gc(args):
    """Sweep captured source, and asset versions, that nothing references.

    The two stores are swept separately because their liveness rules
    differ -- see nebula.assetstore on why they are not one store.
    """
    from nebula import assetstore, codestore

    root, _ = _resolve_archive_cli(args.archive)
    _gc_assets(root, args)
    res = codestore.gc(root, dry_run=not args.delete,
                       include_trash=not args.ignore_trash)
    n = len(res["manifests"]) + len(res["blobs"])
    kb = res["bytes"] / 1024
    print(f"reachable: {res['live_manifests']} manifest(s), {res['live_blobs']} blob(s)")
    if not n:
        print("nothing to collect")
        return
    verb = "would delete" if res["dry_run"] else "deleted"
    print(f"{verb}: {len(res['manifests'])} manifest(s), {len(res['blobs'])} blob(s) "
          f"({kb:.1f} KB)")
    if res["dry_run"]:
        print("(dry run -- pass --delete to actually remove them)")


def _gc_assets(root, args) -> None:
    from nebula import assetstore

    res = assetstore.gc(root, dry_run=not args.delete,
                        include_trash=not args.ignore_trash)
    if res["skipped"]:
        # Never let a partial sweep read as a clean one: the blobs spared
        # are exactly the ones whose safety could not be established.
        warn(f"warning: asset blob collection skipped -- {res['skipped']}")
        warn(f"    fix: repair the asset record (see 'nebula check "
            f"{args.archive}'), then re-run")
        return
    print(f"assets: {res['live_blobs']} version(s) still referenced")
    if res["blobs"]:
        verb = "would delete" if res["dry_run"] else "deleted"
        print(f"{verb}: {len(res['blobs'])} asset version(s) "
              f"({res['bytes'] / 1024:.1f} KB)")


def cmd_hold(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        _find_session_dir(root, args.run_id)
    except FileNotFoundError:
        err(f"no session {args.run_id!r} under {root}")
        sys.exit(1)

    if args.duration:
        try:
            seconds = parse_duration(args.duration)
        except ValueError:
            err(f"bad duration {args.duration!r} (try 2h, 90m, 45s, 1d)")
            sys.exit(1)
        until = hold_session(root, args.run_id, seconds=seconds)
        print(f"holding {args.run_id} until {until}")
        return

    # No duration: hold indefinitely and block, so the hold lasts exactly
    # as long as this command runs. The hold is also written to disk, so if
    # this process is killed uncleanly the session stays held -- run
    # `nebula release {id}` to clear a leftover hold.
    hold_session(root, args.run_id, seconds=None)
    print(f"holding {args.run_id} indefinitely. Press Ctrl-C to release.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        release_session(root, args.run_id)
        print(f"\nreleased {args.run_id}")


def cmd_release(args):
    root, _ = _resolve_archive_cli(args.archive)
    try:
        had_hold = release_session(root, args.run_id)
    except FileNotFoundError:
        err(f"no session {args.run_id!r} under {root}")
        sys.exit(1)
    if had_hold:
        print(f"released hold on {args.run_id}")
    else:
        print(f"{args.run_id} had no hold")


def _local_context(root):
    """`(owner, archive_id)` for the archive being queried, so a traversal
    prints the shortest ref that still names each node from here -- bare
    inside this archive, a URI once it crosses out of it."""
    from nebula.config import read_settings

    try:
        settings = read_settings(root, apply_env=False)
        return settings.user or None, settings.id or None
    except Exception:       # noqa: BLE001 -- an odd archive.yaml is not fatal
        return None, None


def cmd_upstream(args):
    root, name = _resolve_archive_cli(args.archive)
    nodes = graph.upstream(root, args.run_id, args.filename, archive_name=name)
    if not nodes:
        print("(no upstream dependencies recorded)")
        return
    mine, mine_id = _local_context(root)
    for n in nodes:
        print(n.describe(relative_to=mine, archive_id=mine_id))


def cmd_downstream(args):
    root, name = _resolve_archive_cli(args.archive)
    nodes = graph.downstream(
        root,
        args.run_id,
        args.filename,
        archive_name=name,
        also_search_archives=args.also_search or [],
    )
    if not nodes:
        print("(nothing downstream recorded)")
        return
    mine, mine_id = _local_context(root)
    for n in nodes:
        print(n.describe(relative_to=mine, archive_id=mine_id))


def cmd_stale(args):
    root, _ = _resolve_archive_cli(args.archive)
    conn = index.open_fresh(root)
    stale = index.flag_stale_open_sessions(conn, older_than_hours=args.hours)
    conn.close()
    if not stale:
        print(f"no sessions open longer than {args.hours}h")
        return
    for row in stale:
        print(f"{row['run_id']}  opened {row['created']}  "
              f"{index.session_path(root, row)}")


def _location_mark(loc) -> str:
    if loc.kind == "path":
        return "✓" if loc.available else "✗ (not mounted?)"
    # Recorded, but nebula has no client. Say which it is rather than
    # showing a ✗ that reads as "broken".
    return "— (remote; no client yet)"


def cmd_archives(args):
    """List archives, keyed by the name each one declares for itself (its
    archive.yaml), not by the machine-local nickname(s) registry.yaml
    files them under -- those are shown too, but only with --long, since
    they are this machine's business, not the archive's."""
    from nebula.registry import Location

    reg = get_registry()
    moved = reg.migrate()
    if moved:
        warn(f"note: renamed archives.yaml -> {moved.name} (it was one "
            f"character from an archive's own archive.yaml)")
    if args.add_location or args.remove_location:
        return _edit_locations(reg, args)

    archives = reg.all()   # {nickname: ArchiveConfig}
    if not archives:
        print(f"no archives registered in {reg.path}")
        return

    # The one collision minting cannot prevent: two archives created where
    # neither knew about the other. Reported here because this is where both
    # are finally visible at once, and because two archives sharing an id are
    # indistinguishable to every ref that names either.
    for shared, nicknames in reg.find_id_collisions():
        warn(f"warning: {' and '.join(nicknames)} both claim the archive id "
             f"~{shared}. Refs naming it cannot tell them apart -- re-mint "
             f"whichever has fewer refs pointing at it by clearing 'id:' in "
             f"its archive.yaml and re-registering.")

    # More than one nickname can point at the same archive -- a manually
    # added alias, or the automatic <user>-<name> fallback for a name
    # collision -- so group entries by (owner, declared name) and show
    # each archive once, not once per door in.
    groups: Dict[tuple, list] = {}
    for nickname, cfg in archives.items():
        groups.setdefault(cfg.key, []).append((nickname, cfg))

    # Two people can declare the same archive name, and the plain listing
    # would then print two identical-looking rows -- leaving no way to say
    # which one a command should act on. Where that happens, the owner is
    # shown alongside, since that is what actually tells them apart.
    name_counts: Dict[str, int] = {}
    for key in groups:
        name_counts[key[1]] = name_counts.get(key[1], 0) + 1

    NAME_W = 15
    for key, entries in sorted(groups.items(), key=lambda kv: kv[1][0][1].uri_name.lower()):
        entries.sort(key=lambda ne: ne[0])
        primary = entries[0][1]
        official = primary.uri_name
        if name_counts.get(official, 0) > 1:
            official = f"{official} ({primary.user or 'no owner'})"
        nicknames = [n for n, _ in entries]

        # Union every location any alias for this archive knows about:
        # each `nebula register` call only ever appends to the one entry
        # it targets, so two aliases can otherwise diverge.
        seen = set()
        locations = []
        for _, cfg in entries:
            for loc in cfg.locations:
                lk = (loc.kind, loc.value)
                if lk not in seen:
                    seen.add(lk)
                    locations.append(loc)

        if not args.long:
            # Pad to the column, but never let a long name run into the
            # path -- a disambiguated one ("shared (jane@lab.edu)") is well
            # over the column width, and the two would otherwise touch.
            padded = official.ljust(NAME_W) + " "
            head = hl(padded)
            for i, loc in enumerate(locations):
                label = f"  [{loc.label}]" if loc.label else ""
                pref = "" if i == 0 else " " * len(padded)
                print(f"{head if i == 0 else pref}{loc.value}{label}  {_location_mark(loc)}")
                head = ""
            continue

        kind_note = f" [{primary.kind}]"
        # The id, because it is the durable half of every URI into this
        # archive -- the name above it is a label that can change.
        id_note = f"  ~{primary.archive_id}" if primary.archive_id else ""
        print(f"{hl(official)}{id_note}{kind_note}")
        others = [n for n in nicknames if n != official]
        if others or nicknames == [official]:
            print(f"  aliases: {', '.join(nicknames)}")
        for loc in locations:
            label = f"  [{loc.label}]" if loc.label else ""
            print(f"    {loc.value}{label}  {_location_mark(loc)}")
        if primary.git_org:
            print(f"  git_org: {primary.git_org}")
        root = next((loc.path for loc in locations
                    if loc.kind == "path" and loc.available), None)
        if root is None:
            warn("  settings: unavailable (not mounted)")
        else:
            try:
                settings = config.read_settings(root, apply_env=False)
                print(f"  settings: on_overwrite={settings.on_overwrite} "
                      f"capture_code={settings.capture_code} "
                      f"auto_index={settings.auto_index} "
                      f"asset_policy={settings.asset_policy}")
            except config.ConfigError as e:
                warn(f"  settings: {e}")
        print()


def _edit_locations(reg, args):
    from nebula.registry import Location

    nickname = args.archive
    if not nickname:
        err("--add-location/--remove-location need an archive nickname")
        sys.exit(1)
    try:
        if args.remove_location:
            cfg = reg.remove_location(nickname, args.remove_location)
            print(f"{nickname}: removed {args.remove_location}")
        else:
            kind = "url" if "://" in args.add_location else "path"
            cfg = reg.add_location(
                nickname, Location(kind=kind, value=args.add_location,
                                   label=args.label or ""),
                first=args.prefer)
            where = "preferred" if args.prefer else "added"
            print(f"{nickname}: {where} {kind} {args.add_location}")
    except (KeyError, ValueError) as e:
        err(str(e))
        sys.exit(1)
    for i, loc in enumerate(cfg.locations):
        print(f"  {i + 1}. {loc.value}" + (f"  [{loc.label}]" if loc.label else ""))


def cmd_contacts(args):
    """Local petnames, and the identities each person has used."""
    from nebula import contacts as contacts_mod

    book = contacts_mod.get_contacts()
    try:
        if args.add:
            got = book.add_identity(args.petname, args.add,
                                    since=args.since, display=args.display or "")
            print(f"{got.petname}: now {got.current}")
        elif args.forget:
            book.forget(args.forget)
            print(f"forgot {args.forget}")
        elif args.who:
            print(book.current_for(book.resolve(args.who)))
            return
        known = book.all()
        if not known:
            print(f"no contacts in {book.path}")
            return
        for petname, c in sorted(known.items()):
            print(f"{c.alias:28} {c.label}")
            for one in c.former:
                print(f"    was  {one}")
            print(f"    now  {c.current}")
    except (ValueError, OSError) as e:
        err(str(e))
        sys.exit(1)


def cmd_collection(args):
    """Collections: nestable, curated sets of refs."""
    from nebula import collection as collection_mod

    root, label = _resolve_archive_cli(args.archive)
    act = args.collection_action
    try:
        if act == "list":
            colls = collection_mod.list_all(root)
            if not colls:
                print("(no collections in this archive)")
                return
            for c in colls:
                title = f"  {c.title}" if c.title else ""
                print(f"{c.name:24} {len(c.entries):3} entrie(s){title}")
            return

        if act == "new":
            c = collection_mod.create(root, args.name, title=args.title or "")
            print(f"created {collection_mod.path_for(root, c.name)}")
            return

        if act == "rm":
            print("removed" if collection_mod.delete(root, args.name)
                  else f"no collection {args.name!r}")
            return

        if act == "rename":
            coll = collection_mod.rename(root, args.name, args.new,
                                         title=args.title)
            print(f"renamed to {coll.name}")
            print(f"  {collection_mod.path_for(root, coll.name)}")
            return

        if act == "add":
            for ref in args.refs:
                collection_mod.add(root, args.name, ref, note=args.note or "")
                print(f"added {ref} to {args.name}")
            return

        if act == "remove":
            for ref in args.refs:
                collection_mod.remove(root, args.name, ref)
                print(f"removed {ref} from {args.name}")
            return

        if act == "show":
            _print_collection(collection_mod.tree(root, args.name))
            return
    except (collection_mod.CollectionError, ValueError) as e:
        err(str(e))
        sys.exit(1)


def _print_collection(node, indent=0):
    pad = " " * indent
    if node.get("missing"):
        print(f"{pad}[{node['name']}]  (no such collection)")
        return
    title = f"  -- {node['title']}" if node.get("title") else ""
    print(f"{pad}[{node['name']}]{title}"
          + ("   (cycle)" if node.get("cycle") else "")
          + ("   (depth limit)" if node.get("truncated") else ""))
    for e in node.get("entries", []):
        mark = "ok" if e["exists"] else ("??" if not e["resolved"] else "!!")
        note = f"   -- {e['note']}" if e.get("note") else ""
        why = f"   ({e['note_error']})" if e.get("note_error") else ""
        print(f"{pad}  {mark} {e['kind']:10} {e['ref']}{note}{why}")
        if e.get("child"):
            _print_collection(e["child"], indent + 4)


def cmd_view(args):
    """Saved searches."""
    from nebula import views as views_mod

    root, _ = _resolve_archive_cli(args.archive)
    act = args.view_action
    try:
        if act == "list":
            found = views_mod.list_all(root)
            if not found:
                print("(no saved views in this archive)")
                return
            for v in found:
                bits = [f"query={v.query!r}" if v.query else "no query"]
                if v.fields:
                    bits.append("fields=" + ",".join(v.fields))
                if v.date_from or v.date_to:
                    bits.append(f"dates={v.date_from or '*'}..{v.date_to or '*'}")
                print(f"{v.name:24} {'; '.join(bits)}")
            return

        if act == "save":
            v = views_mod.save(root, args.name, query=args.query or "",
                               title=args.title or "",
                               fields=(args.fields.split(",") if args.fields else None),
                               date_from=args.date_from, date_to=args.date_to)
            print(f"saved {views_mod.path_for(root, v.name)}")
            return

        if act == "rm":
            print("removed" if views_mod.delete(root, args.name)
                  else f"no view {args.name!r}")
            return

        if act == "run":
            res = views_mod.run(root, args.name)
            hits = res["items"]
            print(f"{len(hits)} match(es) in {res['n_sessions']} session(s)")
            for hit in hits:
                print(f"  {hit['run_id']}/{hit['item'].name}")
            return
    except (views_mod.ViewError, ValueError) as e:
        err(str(e))
        sys.exit(1)


def cmd_search(args):
    """Search artefacts across every session in an archive -- the CLI
    counterpart to the Navigator's search bar, and driven by the exact
    same query grammar (see nebula.navigator.model.search_items)."""
    from nebula.navigator import model

    query = " ".join(args.query) if args.query else ""
    fields = args.fields.split(",") if args.fields else None
    sources = args.sources if args.sources else None
    try:
        res = model.search_items(
            args.archive, query, fields=fields,
            date_from=args.date_from, date_to=args.date_to,
            sources=sources, limit=args.limit,
        )
    except model.SearchSyntaxError as e:
        err(f"bad query: {e}")
        sys.exit(1)
    if args.json:
        print(json.dumps({
            "truncated": res["truncated"], "n_sessions": res["n_sessions"],
            "n_scanned": res["n_scanned"],
            "items": [{"run_id": h["run_id"], "filename": h["item"].name,
                       "session_path": h["session_path"],
                       "tags": h["tags"],
                       "validity": h["item"].validity} for h in res["items"]],
        }, indent=2))
        return
    hits = res["items"]
    if not hits:
        print("no matches")
    color = color_enabled(sys.stdout)
    for h in hits:
        tag_str = ",".join(h["tags"]) if h["tags"] else "-"
        lvl = h["item"].validity
        badge = _validity_badge(lvl, color)
        print(f"{_validity_name(h['run_id'] + '/' + h['item'].name, lvl, color)}  "
              f"{badge + '  ' if badge else ''}[{tag_str}]")
    suffix = "+" if res["truncated"] else ""
    print(f"\n{len(hits)}{suffix} match(es) -- {res['n_scanned']} artefact(s) "
          f"scanned in {res['n_sessions']} session(s)")


def cmd_whoami(args):
    from nebula import identity

    if args.set_user:
        try:
            warnings = identity.validate_identity(args.set_user)
            path = identity.set_user(args.set_user)
        except identity.IdentityError as e:
            err(str(e))
            sys.exit(1)
        print(f"wrote {path}")
        # Advisory, so it goes to stderr and does not fail the command --
        # but it is shown every time, because a name chosen now is the one
        # baked into every URI written afterwards. Flush first: stdout block
        # -buffers when piped and stderr does not, so without this the two
        # streams interleave backwards.
        sys.stdout.flush()
        for warning in warnings:
            warn(f"warning: {warning}")

    user = identity.get_user()
    if not user:
        warn("(no user name set -- 'nebula whoami --set <name>' to pick one)")
        print(f"would be stored in {identity.identity_path()}", file=sys.stderr)
        return

    info = identity.describe_identity(user)
    print(hl(info["user"]))
    sys.stdout.flush()
    # Detail goes to stderr so that `nebula whoami` in a script still yields
    # exactly the name, as it always has, while a human at a terminal sees
    # what it is worth. Never claim more than is true: nothing is verified,
    # and an authority is a namespace, not a vouching.
    where = ("none -- reads as " + info["qualified"] if not info["explicit"]
             else info["authority_label"])
    print(f"  authority: {where}", file=sys.stderr)
    print(f"  status:    {info['status']} (nebula does not check this yet)",
          file=sys.stderr)


def cmd_default(args):
    """Show or set the archive A! refers to."""
    reg = get_registry()
    if args.archive is None:
        current = reg.default_nickname()
        if current:
            print(current)
        else:
            warn(f"(no default archive set -- 'nebula default <archive>' "
                f"to pick what {DEFAULT_ARCHIVE_TOKEN} means)")
        return
    try:
        cfg = reg.resolve_one(args.archive)
    except KeyError as e:
        err(str(e))
        sys.exit(1)
    reg.set_default(cfg.nickname)
    print(f"{DEFAULT_ARCHIVE_TOKEN} -> {cfg.nickname}")


def cmd_uri(args):
    """Print the fully-qualified nebula:// URI for something in an archive.

    Two directions, one command:

      nebula uri postdoc S-26-0152 diode.graf   -> mint a URI for it
      nebula uri nebula://.../diode.graf        -> find it on this machine

    The URI itself goes to stdout and everything else to stderr, so
    `nebula uri arc 12 raw.csv` is usable in a script (`URI=$(nebula uri
    ...)`) while a person at a terminal still sees the path and the
    caveats. Same split as `nebula whoami`, for the same reason.
    """
    from nebula import uris

    root, _ = _resolve_archive_cli(args.target)
    session = _run_id_from_target(args.target, args.run_id)
    file = args.file
    collection = args.collection
    asset = args.asset

    if uris.is_uri(args.target):
        # Re-mint from the parsed ref rather than echoing the input: that is
        # what makes this a check and not a no-op. A URI that comes back
        # unchanged resolved here; one that cannot be parsed never got this
        # far. Anything typed explicitly still wins, so a URI plus arguments
        # does what was typed rather than a confusing mixture.
        _, ref = uris.resolve(args.target)
        file = file or (ref.file if session == ref.session else None)
        collection = collection or ref.collection
        asset = asset or ref.asset

    if session:
        session = _run_id_for(root, session)

    try:
        info = uris.describe(root, session=session, file=file,
                             collection=collection, asset=asset)
    except uris.UriError as e:
        err(str(e))
        sys.exit(1)

    if args.json:
        print(json.dumps(info.to_dict(), indent=2))
        return

    print(paint(info.uri, _URI_STYLE, color_enabled(sys.stdout)))
    sys.stdout.flush()
    print(f"  kind:   {info.kind}", file=sys.stderr)
    print(f"  owner:  {info.user}", file=sys.stderr)
    if info.archive_id:
        print(f"  archive: {info.archive} (id ~{info.archive_id}, which is "
              f"what survives a rename)", file=sys.stderr)
    else:
        print(f"  archive: {info.archive} (no id -- this URI resolves by "
              f"name, so renaming the archive would break it)",
              file=sys.stderr)
    if info.path:
        state = "" if info.exists else "  (nothing there right now)"
        print(f"  path:   {info.path}{state}", file=sys.stderr)
    for warning in info.warnings:
        warn(f"  warning: {warning}")


def manual_rename_modes():
    from nebula.manual import RENAME_REF_MODES
    return list(RENAME_REF_MODES)


def cmd_rename(args):
    from nebula import manual

    # Lenient, like the transfer commands: renaming in an unregistered
    # scratch archive by path is the common case, not an error.
    root, _ = _resolve_archive_cli(args.archive)
    try:
        plan = manual.plan_rename(root, args.run_id, args.file,
                                  args.new_name, refs=args.refs)
    except (ValueError, OSError, KeyError) as e:
        err(str(e))
        sys.exit(1)

    print(f"{plan['run_id']}: {plan['from']} -> {plan['to']}")
    if plan["n_local"] or plan["n_foreign"]:
        where = [f"{plan['n_local']} in this archive"]
        if plan["n_foreign"]:
            where.append(f"{plan['n_foreign']} in other registered archives")
        verb = "would be left pointing at the old name" if args.refs == "none" \
            else "would be updated"
        print(f"  {' and '.join(where)} {verb}")
        for hit in plan["referrers"][:10]:
            print(f"    {hit['archive']}|{hit['run_id']}/{hit['file']}")
        if len(plan["referrers"]) > 10:
            print(f"    ...and {len(plan['referrers']) - 10} more")
    else:
        print("  nothing in reach references it")
    if args.refs != "all":
        # Never let "no references found" read as "safe": the archives we
        # cannot see are exactly the ones a citation would come from.
        sys.stdout.flush()
        warn("  note: only this archive was searched; refs from archives not "
            "registered here cannot be seen")
    if not args.no_history:
        print("  the old name stays resolvable (recorded in the rename log)")
    else:
        print("  NOT recorded: refs to the old name will not resolve")

    if args.dry_run:
        return
    try:
        got = manual.rename_file(root, args.run_id, args.file,
                                 args.new_name, refs=args.refs,
                                 record_history=not args.no_history,
                                 allow_frozen=args.reopen, plan=plan)
    except (ValueError, OSError, RuntimeError, KeyError) as e:
        err(str(e))
        sys.exit(1)
    print(f"renamed; {got['updated']} ref(s) updated")


def cmd_register(args):
    """Add an archive to this machine's registry (~/.nebula/registry.yaml),
    so it can be addressed by a short nickname instead of its full path.

    The registry entry is keyed by that nickname, which defaults to the
    name the archive declares for itself (in its own archive.yaml) -- but
    is purely local and never travels with the archive, so two people (or
    two registrations of the same archive) can use different nicknames for
    it. The positional NICKNAME argument overrides the default, for the
    rare case where the declared name collides with one already
    registered, or you would just rather call it something else.

    --remove NICKNAME drops one entry (files are untouched); --prune drops
    every entry whose location no longer exists on disk. Either can be
    combined with the other, and both skip the normal register flow (ROOT
    is not required with either).
    """
    reg = get_registry()

    if args.prune:
        gone = reg.prune()
        if not gone:
            print("nothing to prune -- every registered location still exists")
        else:
            for nickname, cfg in gone:
                warn(f"pruned '{nickname}' -- {cfg.root} no longer exists")

    if args.remove:
        try:
            # Every entry pointing at that archive, not just the one whose
            # key was typed: an archive reachable under several nicknames
            # would otherwise still be listed afterwards, and --remove would
            # look like it had done nothing.
            gone_entries = reg.unregister_all(args.remove)
        except KeyError as e:
            err(str(e).strip("\"'"))
            sys.exit(1)
        cfg = gone_entries[0]
        names = ", ".join(f"'{hl(c.nickname)}'" for c in gone_entries)
        also = " (and its aliases)" if len(gone_entries) > 1 else ""
        print(f"removed {names}{also} from the registry "
              f"(files at {cfg.root} untouched)")
        # Another archive can declare the same name. Say so: the row that
        # is still there looks exactly like the one that just went.
        still = [c.nickname for c in reg.all().values()
                 if c.declared_name == cfg.declared_name]
        if still:
            # Flush first: stdout block-buffers when piped and stderr does
            # not, so without this the two streams interleave backwards.
            sys.stdout.flush()
            warn(f"note: {len(still)} other archive(s) still declare the name "
                 f"{cfg.declared_name!r} ({', '.join(sorted(still))}) -- "
                 f"'nebula archives' shows their owners")

    if args.prune or args.remove:
        return

    if not args.root:
        err("register needs ROOT (or --remove NAME / --prune)")
        sys.exit(1)

    from nebula.config import archive_identity

    root = Path(args.root)
    if args.nickname and not root.exists() and Path(args.nickname).exists():
        root, args.nickname = Path(args.nickname), None   # tolerate reversed arguments
    ident = archive_identity(root)
    cfg = reg.register_archive(root, git_org=args.git_org, key=args.nickname or None)
    kind = f" ({ident['kind']})" if ident["kind"] != "standard" else ""
    owner = f" owned by {ident['user_display']}" if ident["user"] else ""
    print(f"registered '{hl(cfg.nickname)}'{kind}{owner} -> {cfg.root}")
    if ident["user_note"]:
        warn(f"  note: {ident['user_note']}")
    if not ident["declared"]:
        warn(f"  note: {root/'archive.yaml'} does not name this archive, so its "
            f"folder name was used. 'nebula init' records one.")


def cmd_scan(args):
    """Discover archives under NEBULA_HOME and register what is new."""
    from nebula.registry import nebula_home

    home = Path(args.home) if args.home else nebula_home()
    found = get_registry().discover(home)
    if not found:
        print(f"no new archives under {home}")
        return
    for cfg in found:
        kind = f" ({cfg.kind})" if cfg.kind != "standard" else ""
        print(f"registered '{hl(cfg.nickname)}'{kind} -> {cfg.root}")


def cmd_init(args):
    """Create an archive that knows its own name, owner and kind."""
    from nebula import identity, transfer
    from nebula.config import ArchiveSettings, archive_identity

    settings = ArchiveSettings(
        on_overwrite=args.on_overwrite or "duplicate",
        capture_code=True if args.capture_code is None else args.capture_code,
        auto_index=True if args.auto_index is None else args.auto_index,
        code_max_file_bytes=args.max_file_bytes or 1048576,
    )
    try:
        root = transfer.init_archive(Path(args.root), kind=args.kind,
                                     name=args.name or "", user=args.user or "",
                                     settings=settings)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)

    ident = archive_identity(root)
    print(f"created {ident['kind']} archive '{hl(ident['name'])}' at {root}")
    print(f"  archive.yaml, data/ and code/")
    print(f"  on_overwrite={settings.on_overwrite} capture_code={settings.capture_code} "
          f"auto_index={settings.auto_index}")
    if not ident["user"]:
        # The owner is half of a nebula:// URI, so an archive without one
        # cannot be referred to unambiguously once it leaves this machine.
        warn("\nno user name is set on this machine, so this archive records no "
            "owner.\nRefs into it from elsewhere will be ambiguous -- set one with "
            "'nebula whoami --set <name>',\nthen 'nebula config' this archive again.")
    if args.register:
        cfg = get_registry().register_archive(root)
        print(f"registered as '{hl(cfg.nickname)}'")


#: Fixed registry nickname for `nebula intake --auto`. Scripts hardcode
#: ARCHIVE = AUTO_INTAKE_NICKNAME permanently -- each `--auto` run
#: re-registers this same name against the new intake, so nothing in the
#: script needs to change day to day. After the old intake is merged and
#: its folder removed, resolving this name again fails loudly (see
#: nebula.validate_archive / session.new()'s own missing-archive.yaml
#: warning) instead of silently writing into a deleted archive's ghost.
AUTO_INTAKE_NICKNAME = "auto-intake"


def cmd_intake(args):
    """Create a timestamped intake archive for capturing data."""
    from nebula import transfer

    try:
        root = transfer.new_intake(Path(args.parent), label=args.label or "")
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    print(f"created intake archive {root.name}")
    print(f"  {root}")
    print(f"  sessions here are numbered I-<yy>-<nnnn> and are provisional: "
          f"merging renames them and records what they became.")

    if args.auto:
        from nebula.config import archive_identity

        reg = get_registry()
        previous = reg.try_get(AUTO_INTAKE_NICKNAME)
        if previous is not None and previous.root != root and previous.available:
            warn(f"  note: '{AUTO_INTAKE_NICKNAME}' already pointed at "
                 f"{previous.root}, which still exists on disk -- has it "
                 f"been merged yet? Overwriting the pointer now; that "
                 f"archive is untouched but is no longer reachable as "
                 f"'{AUTO_INTAKE_NICKNAME}'.")
        # Not register_archive(): its job is to key by the archive's own
        # declared name and disambiguate a collision as <user>-<name>,
        # which is the opposite of what --auto wants -- this nickname is
        # meant to be force-overwritten every time, unconditionally, so
        # scripts never have to change what they point at.
        ident = archive_identity(root)
        reg.register(AUTO_INTAKE_NICKNAME, root, user=ident["user"] or None,
                     kind=ident["kind"], declared_name=ident["name"])
        print(f"  registered as '{hl(AUTO_INTAKE_NICKNAME)}' -- scripts "
              f"using ARCHIVE = {AUTO_INTAKE_NICKNAME!r} now write here")


def _print_plan(plan, *, verb: str) -> None:
    d = plan.to_dict()
    print(f"{verb}: {d['n_sessions']} session(s), {d['n_files']} file(s), "
          f"{_human_bytes(d['bytes'])}")
    owner = d.get("source_owner") or {}
    if owner.get("claimed"):
        # Said before the file list, not after: this is context for the
        # decision, and nobody reads past a long list of session ids.
        print(f"  from {owner['display']} — {owner['note']}")
    if d["foreign_bytes"]:
        print(f"  including {_human_bytes(d['foreign_bytes'])} belonging to other "
              f"archives")
    for s in d["sessions"]:
        arrow = f" -> {s['new_run_id']}" if s["new_run_id"] != s["run_id"] else ""
        extra = []
        if s["partial"]:
            extra.append(f"{s['omitted']} file(s) omitted")
        if s["note"]:
            extra.append(s["note"])
        print(f"  {s['run_id']}{arrow}  {len(s['files'])} file(s)"
              + (f"  [{'; '.join(extra)}]" if extra else ""))
    for skip in d["skipped"]:
        print(f"  skipped {skip['run_id']}: {skip['note']}")
    for r in d.get("repairs") or []:
        where = f"{r['run_id']}/{r['file']}" if r["file"] else r["run_id"]
        state = (f"-> {r['chosen']}" if r["chosen"]
                 else "; ".join(r["candidates"]) or "no close match")
        print(f"  broken ref in {where}: {r['ref']} ({r['problem']}) {state}")
    for item in d["dangling"]:
        print(f"  dangling {item['ref']}: {item['note']}")
    for warning in d["warnings"]:
        warn(f"  warning: {warning}")


def _human_bytes(n: int) -> str:
    step = 1024.0
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= step
    return f"{value:.1f} TB"


def cmd_export(args):
    from nebula import transfer

    root, _ = _resolve_archive_cli(args.archive)
    try:
        plan = transfer.plan_export(
            root, Path(args.dest), sessions=args.session or None,
            refs=args.ref or None, collection=args.collection,
            include_foreign=not args.exclude_foreign)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    _print_plan(plan, verb="would export" if args.dry_run else "exporting")
    if args.dry_run:
        return
    transfer.export(root, Path(args.dest), plan=plan)
    print(f"wrote fragment to {args.dest}")


def cmd_merge(args):
    from nebula import transfer

    src, _ = _resolve_archive_cli(args.source)
    dst, _ = _resolve_archive_cli(args.dest)
    try:
        plan = transfer.plan_merge(src, dst)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    if args.repair:
        n = transfer.accept_unambiguous_repairs(plan)
        if n:
            print(f"repairing {n} broken ref(s) with their only candidate")
    _print_plan(plan, verb="would merge" if args.dry_run else "merging")
    if args.dry_run:
        return
    if not plan.sessions:
        print("nothing to merge")
        return
    try:
        # Pass the plan we printed: without it merge re-plans, and any
        # repair accepted above would be silently dropped.
        transfer.merge(src, dst, plan=plan, verify=not args.no_verify,
                       lock=not args.no_lock)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    print(f"merged into {plan.dest}; {plan.source} is now locked "
          f"(nebula unlock {args.source} to keep using it)")


def cmd_adopt(args):
    from nebula import transfer

    src, _ = _resolve_archive_cli(args.source)
    dst, _ = _resolve_archive_cli(args.dest)
    try:
        plan = transfer.plan_adopt(src, dst, sessions=args.session or None)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    _print_plan(plan, verb="would adopt" if args.dry_run else "adopting")
    if args.dry_run:
        return
    if not plan.sessions:
        print("nothing to adopt")
        return
    transfer.adopt(src, dst, plan=plan, verify=not args.no_verify)
    print(f"adopted {len(plan.sessions)} session(s) into {plan.dest}; "
          f"{plan.source} was not modified")


def cmd_receive(args):
    """File an incoming fragment where refs into it resolve."""
    from nebula import transfer

    try:
        plans = transfer.plan_receive(args.source, home=args.home)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    for item in plans:
        where = "already here" if item["exists"] else "new"
        nested = " (nested)" if item["nested"] else ""
        print(f"{item['user'] or 'unknown'}/{item['name']}{nested} -> {item['dest']}"
              f"  [{where}]")
    if args.dry_run:
        return
    got = transfer.receive(args.source, home=args.home,
                           overwrite_foreign=args.overwrite_foreign)
    print(f"installed {len(got['installed'])} fragment(s): "
          f"{got['added']} session(s) added, {got['skipped']} already present")
    for c in got["conflicts"]:
        warn(f"  conflict: {c['archive']}/{c['run_id']} differs "
            f"({', '.join(c['files'][:3])}) -- {c['note']}")


def cmd_prune(args):
    from nebula import transfer

    root, _ = _resolve_archive_cli(args.archive)
    try:
        got = transfer.prune(root, force=args.force)
    except transfer.TransferError as e:
        err(str(e))
        sys.exit(1)
    print(f"deleted {got['removed']}")


def cmd_unlock(args):
    from nebula import transfer

    root, _ = _resolve_archive_cli(args.archive)
    got = transfer.unlock(root)
    was = got["was"]
    if was["merged_at"]:
        print(f"unlocked; it had been merged into {was['merged_to']} on {was['merged_at']}")
        print("anything written now will need merging again")
    else:
        print("it was not locked")


class _VersionAction(argparse.Action):
    """--version, computed only when asked for: working out the build stamp
    runs git, which every other command has no reason to pay for."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        from nebula.buildinfo import build_info

        info = build_info()
        print(f"nebula {info['version']}")
        parser.exit()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="nebula")
    parser.add_argument("-V", "--version", action=_VersionAction,
                        help="show which build of nebula this is and exit")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "rebuild", help="rebuild the SQLite index from sidecar files",
        description="Rebuild an archive's index.db from scratch by rereading "
                     "every session's sidecar files. Use this if the index "
                     "looks stale or wrong; nothing on disk outside index.db "
                     "is touched.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.set_defaults(func=cmd_rebuild)

    p = sub.add_parser(
        "ls", help="list sessions",
        description="List an archive's sessions, one per line: id, creation "
                     "time, status, tags, and description.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--tag", help="only sessions carrying this tag")
    p.add_argument("--status", choices=["open", "closed", "crashed"],
                   help="only sessions in this state")
    p.add_argument("--today", action="store_true", help="only sessions created today")
    p.set_defaults(func=cmd_ls)

    p = sub.add_parser(
        "show", help="show details for one session",
        description="Show everything recorded about one session: status, "
                     "tags, description, and its files with their "
                     "derived_from provenance graph.")
    p.add_argument("archive", help="registered archive nickname, a literal "
                                   "path, or a nebula:// URI")
    p.add_argument("run_id", nargs="?", type=_run_id_arg,
                   help="session id -- S-26-0012, or 0012 for the current "
                        "year; optional when the URI already names one")
    p.add_argument("-u", "--uri", action="store_true",
                   help="print each artifact's nebula:// URI")
    p.add_argument("-t", "--tag", "--tags", dest="tags", action="store_true",
                   help="print each artifact's tags")
    p.add_argument("-l", "--long", action="store_true",
                   help="print sha256/size alongside each artifact")
    p.add_argument("-c", "--comment", action="store_true",
                   help="print each artifact's comment")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser(
        "browse", help="interactive cd/ls-style shell for an archive",
        description="Walk an archive's sessions/collections/assets from a "
                     "terminal, without the Navigator GUI: cd, ls, show, "
                     "info, open, reveal, uri, search, tags, annotate.")
    p.add_argument("archive", nargs="?", help="registered archive nickname, "
                                              "a literal path, or a nebula:// URI")
    p.add_argument("run_id", nargs="?", type=_run_id_arg,
                   help="start inside this session")
    p.set_defaults(func=cmd_browse)

    p = sub.add_parser(
        "import", help="add external file(s) to an existing session",
        description="Copy or move one or more externally-produced files "
                     "into an already-open session, writing a sidecar for "
                     "each so they are recorded the same way a script's own "
                     "output would be.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("files", nargs="+", help="file(s) to import")
    p.add_argument("--from", dest="origin", help="free-text note on where it came from")
    p.add_argument("--as", dest="dest_name", help="rename the file (single file only)")
    p.add_argument("--move", action="store_true", help="move instead of copy")
    p.add_argument("--reopen", action="store_true",
                   help="allow importing into a session closed on a previous day")
    p.add_argument("--derived-from", nargs="*", dest="derived_from",
                   help="ref(s) this file was derived from")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser(
        "import-new", help="create a new session seeded with external files",
        description="Create a brand-new session and import one or more "
                     "externally-produced files into it in one step -- the "
                     "'import' command for when the session does not exist "
                     "yet.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("files", nargs="+", help="file(s) to seed the session with")
    p.add_argument("--from", dest="origin", help="free-text note on where it came from")
    p.add_argument("--tags", help="comma-separated tags")
    p.add_argument("--description", default="", help="one-line description of the session")
    p.add_argument("--move", action="store_true", help="move instead of copy")
    p.set_defaults(func=cmd_import_new)

    p = sub.add_parser(
        "reconcile", help="write sidecars for files added to a session by hand",
        description="Scan a session (or the whole archive) for files that "
                     "exist on disk but have no sidecar -- e.g. dropped in "
                     "by hand outside nebula -- and write sidecars for them "
                     "so they show up as tracked artifacts.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", nargs="?", type=_run_id_arg,
                   help="limit to one session (default: whole archive)")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser(
        "rm", help="soft-delete an artifact (moves it to the session's .trash/)",
        description="Soft-delete one artifact: its file and sidecar move "
                     "into the session's .trash/ rather than being erased, "
                     "so it can still be recovered by hand.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", help="the artifact's filename")
    p.add_argument("--reason", help="why it's being deleted (recorded in history)")
    p.add_argument("--force", action="store_true",
                   help="delete even if another artifact derives from it")
    p.set_defaults(func=cmd_rm)

    p = sub.add_parser(
        "replace", help="replace an artifact's bytes, trashing the old version",
        description="Replace an artifact's bytes with a new file's, moving "
                     "the old version into .trash/ rather than overwriting "
                     "it in place -- use this instead of 'import --as' when "
                     "the name must stay the same.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", help="the artifact's filename to replace")
    p.add_argument("new_file", help="file whose bytes replace the artifact")
    p.add_argument("--reason", help="why it's being replaced (recorded in history)")
    p.add_argument("--from", dest="origin", help="free-text note on where the new bytes came from")
    p.add_argument("--move", action="store_true", help="move instead of copy the new file")
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser(
        "rename", help="rename an artifact, and decide what happens to refs",
        description="Rename an artifact's file (and sidecar), and rewrite "
                     "any derived_from refs that pointed at the old name so "
                     "they keep resolving -- how far that rewrite reaches is "
                     "controlled by --refs.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", help="the artifact's current filename")
    p.add_argument("new_name", help="the new filename")
    p.add_argument("--refs", choices=manual_rename_modes(), default="local",
                   help="local: rewrite refs in this archive (default); "
                        "all: also every registered archive; "
                        "none: leave refs alone")
    p.add_argument("--no-history", action="store_true",
                   help="do not record the rename, so the old name stops "
                        "resolving. For a name you mistyped seconds ago.")
    p.add_argument("--reopen", action="store_true",
                   help="allow renaming in a session closed on a previous day")
    p.add_argument("--dry-run", action="store_true", help="show what would change, without changing it")
    p.set_defaults(func=cmd_rename)

    p = sub.add_parser(
        "rm-session", help="soft-delete a whole session (moves it to the archive .trash/)",
        description="Soft-delete an entire session: its whole directory "
                     "moves into the archive's top-level .trash/ rather than "
                     "being erased.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("--reason", help="why it's being deleted (recorded in history)")
    p.add_argument("--force", action="store_true",
                   help="delete even if another session references it")
    p.set_defaults(func=cmd_rm_session)

    p = sub.add_parser(
        "reseal", help="re-record an artifact's checksum after an intended edit",
        description="Re-hash an artifact and write the new checksum into "
                     "its sidecar -- for when you deliberately edited a file "
                     "in place and want it to stop being reported as "
                     "'drifted'.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", help="the artifact's filename")
    p.set_defaults(func=cmd_reseal)

    p = sub.add_parser(
        "check", help="report integrity problems in an archive (fsck)",
        description="Walk an archive looking for integrity problems -- "
                     "orphaned files, missing sidecars, checksum drift, "
                     "dangling refs -- and report them with a fix hint for "
                     "each. Read-only: it never changes anything itself.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--no-checksums", action="store_true",
                   help="skip re-hashing files (faster on large archives)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser(
        "config", help="show or edit an archive's settings",
        description="Show an archive's archive.yaml settings, or change "
                     "them with the flags below. With no flags, just prints "
                     "the current settings.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--capture-code", type=_bool_arg, metavar="true|false",
                   help="snapshot first-party source into <archive>/.code on save")
    p.add_argument("--max-file-bytes", type=int, dest="max_file_bytes",
                   help="per-file ceiling for that snapshot")
    p.add_argument("--on-overwrite", choices=OVERWRITE_POLICIES, dest="on_overwrite",
                   help="what a write that would clobber an artifact does: "
                        "duplicate (default), overwrite, or cancel")
    p.add_argument("--auto-index", type=_bool_arg, metavar="true|false", dest="auto_index",
                   help="re-index a session in index.db as it closes "
                        "(off just means readers do that work instead)")
    p.add_argument("--name", type=_archive_name_arg,
                   help="rename the archive -- the label in its nebula:// "
                        "URIs. Safe: refs resolve by the archive's immutable "
                        "id, so existing ones keep working")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser(
        "collection", help="curated, nestable sets of refs",
        description="Manage collections: named, hand-curated sets of refs "
                     "(files, sessions, or other collections) that point at "
                     "things without moving them -- see the subcommands "
                     "below.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    csub = p.add_subparsers(dest="collection_action", required=True)
    csub.add_parser("list", help="list collections")
    q = csub.add_parser("show", help="show a collection and everything under it")
    q.add_argument("name", help="the collection's name")
    q = csub.add_parser("new", help="create an empty collection")
    q.add_argument("name", help="name for the new collection")
    q.add_argument("--title", help="one-line description")
    q = csub.add_parser("rm", help="delete a collection (members are untouched)")
    q.add_argument("name", help="the collection's name")
    q = csub.add_parser("rename", help="rename a collection (rewrites every "
                                       "collections/<old> ref that points at it)")
    q.add_argument("name", help="the collection's current name")
    q.add_argument("new", nargs="?", help="the new name; omit to only set --title")
    q.add_argument("--title", help="one-line description (not a second name)")
    q.set_defaults(collection_action="rename")

    q = csub.add_parser("add", help="add refs -- files, sessions, or collections/<name>")
    q.add_argument("name", help="the collection's name")
    q.add_argument("refs", nargs="+", help="ref(s) to add, e.g. S-26-0012/raw.csv, "
                                          "S-26-0012, or collections/other-name")
    q.add_argument("--note", help="why this belongs here (optional)")
    q = csub.add_parser("remove", help="remove refs from a collection")
    q.add_argument("name", help="the collection's name")
    q.add_argument("refs", nargs="+", help="ref(s) to remove, same spelling as 'add'")
    p.set_defaults(func=cmd_collection)

    p = sub.add_parser(
        "search", help="search artefacts across every session in an archive",
        description="Search artefacts across every session in an archive -- "
                     "the same query grammar as the Navigator GUI's search "
                     "bar. Bare words are a case-insensitive substring match, "
                     "ANDed together. Wrap a term in quotes for an exact "
                     "match of the whole field value: single quotes "
                     "('word') case-insensitively, double quotes (\"word\") "
                     "case-sensitively; * and ? inside quotes are glob "
                     "wildcards (\"twpa*\" reaches twpa-v6 and twpa-v7, a "
                     "bare \"twpa\" reaches neither). Prefix a term with a "
                     "field name to search just that field, e.g. "
                     "tag:'twpa*' -- known fields: filename, tag(s), "
                     "origin/source, session, user_tag(s), comment(s), plus "
                     "type:csv (file extension; type:csv,h5 for several) "
                     "and date:A:B (a range; A/B are YYYY/MM/DD, today, "
                     "now, with offsets like today-5d or now-3h, either "
                     "may be empty), e.g. date:today-5d:today. Combine "
                     "clauses with && || ! and parentheses (whitespace "
                     "means &&): \"(tag:'TWPA*' && filename:'MP24B_*.py') "
                     "|| date:2026/09/12:today\". "
                     "Remember to quote the whole query at the shell so its "
                     "own quotes survive, e.g. nebula search postdoc "
                     "\"tag:'twpa*'\".")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("query", nargs="*", help="search query (see above); "
                   "multiple words are ANDed, same as one space-separated query")
    p.add_argument("--fields", help="comma-separated fields to search by default "
                   "when a clause has no field: prefix: filename,tags,origin,"
                   "session,user_tags,comments (default: all of them)")
    p.add_argument("--date-from", dest="date_from", metavar="YYYY-MM-DD",
                   help="only artefacts created on/after this date")
    p.add_argument("--date-to", dest="date_to", metavar="YYYY-MM-DD",
                   help="only artefacts created on/before this date")
    p.add_argument("--sources", nargs="*", choices=("script", "external", "unrecorded"),
                   help="restrict to how the artefact got here")
    p.add_argument("--limit", type=int, default=1000, help="cap on results (default 1000)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser(
        "view", aliases=["saved-search"], help="saved searches",
        description="Manage saved searches: a stored 'search' query under a "
                     "name, so a search you run often does not need "
                     "retyping. See the subcommands below.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    vsub = p.add_subparsers(dest="view_action", required=True)
    vsub.add_parser("list", help="list saved views")
    q = vsub.add_parser("save", help="create or overwrite a view")
    q.add_argument("name", help="name for the saved view")
    q.add_argument("--query", help="search terms (ANDed)")
    q.add_argument("--title", help="one-line description")
    q.add_argument("--fields", help="comma-separated: filename,tags,origin,session,"
                                    "user_tags,comments")
    q.add_argument("--date-from", dest="date_from", metavar="YYYY-MM-DD")
    q.add_argument("--date-to", dest="date_to", metavar="YYYY-MM-DD")
    q = vsub.add_parser("rm", help="delete a view")
    q.add_argument("name", help="the view's name")
    q = vsub.add_parser("run", help="run a view and list what it matches")
    q.add_argument("name", help="the view's name")
    p.set_defaults(func=cmd_view)

    p = sub.add_parser(
        "annotate",
        help="show or edit user tags/comment on a session or file (mutable; "
             "never touches sidecars)",
        description="Show or edit the mutable user tags and comment on a "
                     "session or one of its files -- the notes-you-add-later "
                     "layer, kept apart from the sidecar's own immutable "
                     "record of what happened. With no edit flags, just "
                     "prints the current tags/comment.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg,
                   help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", nargs="?",
                   help="artifact filename; omit to annotate the session itself")
    p.add_argument("--set-tags", metavar="T,T",
                   help="replace the user tags (empty string clears them)")
    p.add_argument("--add-tags", metavar="T,T", help="add user tags")
    p.add_argument("--rm-tags", metavar="T,T", help="remove user tags")
    p.add_argument("--comment", help="set the comment (empty string clears it)")
    p.set_defaults(func=cmd_annotate)

    p = sub.add_parser(
        "validity",
        help="show or set a file's validity status (normal/warning/error/"
             "critical), kept as a permanent history",
        description="Show or change the validity status of artefacts -- a "
                     "loud flag for data found to be flawed after the fact, "
                     "so it stays findable but is never mistaken for good data. "
                     "Levels: 0 normal (default), 1 warning (a caveat), "
                     "2 error (known error, some data usable), 3 critical "
                     "(do not use). Every change is appended to "
                     "<session>/validity.yaml with who/when/why and is never "
                     "removed; set 'normal' with a reason to clear a flag. "
                     "With no --set, prints the status history.",
        epilog="examples:\n"
               "  nebula validity lab 0012                    # flagged files + history\n"
               "  nebula validity lab 0012 sweep.csv --set error \\\n"
               "      --reason 'first 3 points taken before warm-up'\n"
               "  nebula validity lab 0012 --all --set warning   # prompts for a reason\n"
               "  nebula validity lab --search 'tag:rig-b date:2026-11-03' --set critical",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", nargs="?", type=_run_id_arg,
                   help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("files", nargs="*", help="artifact filename(s)")
    p.add_argument("--set", dest="level", metavar="LEVEL",
                   help="new status: normal|warning|error|critical (or 0-3)")
    p.add_argument("--reason", "-m",
                   help="why (required; prompted for if omitted in a terminal)")
    p.add_argument("--all", action="store_true",
                   help="every file in the session")
    p.add_argument("--search", metavar="QUERY",
                   help="act on every file a search matches, across sessions "
                        "(same grammar as `nebula search`)")
    p.add_argument("--yes", "-y", action="store_true",
                   help="don't ask before changing several files")
    p.set_defaults(func=cmd_validity)

    p = sub.add_parser(
        "gc", help="delete captured source code nothing references",
        description="Delete captured-source snapshots in <archive>/.code "
                     "that no surviving artifact's sidecar references any "
                     "more. Defaults to a dry run -- pass --delete to "
                     "actually remove anything.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--delete", action="store_true",
                   help="actually delete (default is a dry run)")
    p.add_argument("--ignore-trash", action="store_true",
                   help="also collect code referenced only by trashed sessions "
                        "(they can no longer be restored intact)")
    p.set_defaults(func=cmd_gc)

    p = sub.add_parser(
        "hold",
        help="keep a session appendable past its start day (e.g. across midnight)",
        description="Keep a session open for appending past the day it was "
                     "created on -- normally a session is only writable on "
                     "its start day. With no DURATION, holds indefinitely "
                     "and blocks until Ctrl-C.",
    )
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument(
        "duration",
        nargs="?",
        help="how long to hold, e.g. 2h / 90m / 45s / 1d. Omit to hold "
             "until this command is stopped with Ctrl-C.",
    )
    p.set_defaults(func=cmd_hold)

    p = sub.add_parser(
        "release", aliases=["close"],
        help="clear a hold placed with 'hold' (does not change open/closed status)",
        description="Clear a hold placed with 'hold', so the session goes "
                     "back to normal day-based write rules. Does not close "
                     "the session itself.",
    )
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser(
        "upstream", help="what did this artifact depend on",
        description="Trace one artifact's derived_from provenance backward: "
                     "everything it was recorded as having come from.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("filename", help="the artifact's filename")
    p.set_defaults(func=cmd_upstream)

    p = sub.add_parser(
        "downstream", help="what depends on this artifact",
        description="Trace one artifact's derived_from provenance forward: "
                     "everything recorded as having come from it. Only "
                     "searches this archive unless --also-search names "
                     "others.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("run_id", type=_run_id_arg, help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("filename", help="the artifact's filename")
    p.add_argument("--also-search", nargs="*", help="other registered archive nicknames to scan")
    p.set_defaults(func=cmd_downstream)

    p = sub.add_parser(
        "index", help="index status and freshness",
        description="Show an archive's index.db status: whether it is "
                     "stale relative to the sidecars on disk, and how many "
                     "sessions/artifacts it knows about. Pass --rebuild to "
                     "rebuild it from scratch instead of just reporting.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--rebuild", action="store_true", help="rebuild from scratch instead")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser(
        "seal", help="declare a past year finished (sweeps skip it)",
        description="Mark a year as finished, so freshness sweeps stop "
                     "re-checking its sessions every time. Refuses the "
                     "current year, or one with open sessions, unless "
                     "--force.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("year", help="the year to seal, e.g. 2025")
    p.add_argument("--force", action="store_true",
                   help="seal even the current year, or one with open sessions")
    p.set_defaults(func=cmd_seal)

    p = sub.add_parser(
        "unseal", help="remove a year's seal",
        description="Undo 'seal': the year goes back to being checked by "
                     "every freshness sweep.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("year", help="the year to unseal, e.g. 2025")
    p.set_defaults(func=cmd_unseal)

    p = sub.add_parser(
        "stale", help="find sessions left open too long",
        description="List sessions that have been open longer than "
                     "--hours without being closed -- likely abandoned by a "
                     "crashed or forgotten script.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("--hours", type=float, default=24.0,
                   help="how long a session may stay open before it counts as stale (default 24)")
    p.set_defaults(func=cmd_stale)

    p = sub.add_parser(
        "archives",
        help="list registered archives and where they live",
        description="List every archive this machine's registry.yaml knows "
                     "about, keyed by the name each archive declares for "
                     "itself (its archive.yaml), with the location(s) it "
                     "was found at last time and whether each is currently "
                     "mounted. Pass an archive nickname with --add-location "
                     "or --remove-location to edit its registered "
                     "locations instead of listing.")
    p.add_argument("archive", nargs="?",
                   help="an archive's registry nickname, to edit its "
                        "locations with --add-location/--remove-location "
                        "(omit to just list every archive)")
    p.add_argument("-l", "--long", action="store_true",
                   help="also show each archive's kind, every nickname "
                        "registered for it, and its archive.yaml settings "
                        "(on_overwrite, capture_code, auto_index, "
                        "asset_policy, git_org)")
    p.add_argument("--add-location", metavar="PATH_OR_URL",
                   help="record another place this archive lives (appended, "
                        "so it does not displace the working copy)")
    p.add_argument("--prefer", action="store_true",
                   help="with --add-location, put it first instead")
    p.add_argument("--label", help="a name for the location: 'lab NAS', 'laptop'")
    p.add_argument("--remove-location", metavar="PATH_OR_URL",
                   help="forget one location (the last one cannot be removed)")
    p.set_defaults(func=cmd_archives)

    p = sub.add_parser(
        "contacts", help="local petnames for people, and the ids they have used",
        description="Manage local petnames (short, memorable names you "
                     "choose) mapped to the identities -- e.g. "
                     "orcid/github/email -- a person has used over time, so "
                     "refs and archive ownership can be shown by a name you "
                     "recognise. With no flags, lists every contact.")
    p.add_argument("petname", nargs="?", help="the local shorthand, e.g. grant")
    p.add_argument("--add", metavar="ID",
                   help="record an identity for this petname; appended, so it "
                        "becomes the one new refs use")
    p.add_argument("--since", help="when it became current (free text, e.g. 2022-01)")
    p.add_argument("--display", help="how to show them, e.g. 'Grant Giesbrecht'")
    p.add_argument("--forget", metavar="PETNAME", help="drop a contact entirely")
    p.add_argument("--who", metavar="ID_OR_ALIAS",
                   help="print the current identity for a petname or an old id")
    p.set_defaults(func=cmd_contacts)

    p = sub.add_parser(
        "init", help="create an archive",
        description="Create a new archive at ROOT: an archive.yaml "
                     "declaring its name/owner/kind, plus empty data/ and "
                     "code/ directories. Pass --register to also add it to "
                     "this machine's registry.yaml in the same step.")
    p.add_argument("root", help="directory to create the archive in (created if missing)")
    p.add_argument("--kind", choices=("standard", "intake", "fragment"),
                   default="standard",
                   help="standard: a normal archive (default); intake: a "
                        "temporary landing zone later merged into one; "
                        "fragment: an excerpt received from someone else")
    p.add_argument("--name", type=_archive_name_arg,
                   help="the label it will carry in nebula:// URIs "
                        "(default: the folder name). An immutable id is "
                        "minted alongside it, so this stays renameable")
    p.add_argument("--user", help="who owns it (default: your local identity)")
    p.add_argument("--register", action="store_true", help="also register it")
    p.add_argument("--on-overwrite", choices=OVERWRITE_POLICIES, dest="on_overwrite",
                   help="what a colliding write does (default: duplicate)")
    p.add_argument("--capture-code", type=_bool_arg, metavar="true|false",
                   dest="capture_code", help="snapshot first-party source on save")
    p.add_argument("--auto-index", type=_bool_arg, metavar="true|false",
                   dest="auto_index", help="re-index a session as it closes")
    p.add_argument("--max-file-bytes", type=int, dest="max_file_bytes",
                   help="per-file ceiling for the code snapshot")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser(
        "intake", help="create a timestamped intake archive",
        description="Create an intake archive: a temporary, timestamped "
                     "landing zone (kind=intake) meant to later be merged "
                     "into a standard archive with 'merge'.")
    p.add_argument("parent", help="where to create it")
    p.add_argument("--label", help="appended to the name, e.g. the instrument")
    p.add_argument("--auto", action="store_true",
                   help=f"also (re-)register this intake under the fixed "
                        f"nickname {AUTO_INTAKE_NICKNAME!r}, overwriting "
                        f"any previous entry -- for a daily workflow where "
                        f"scripts hardcode ARCHIVE = {AUTO_INTAKE_NICKNAME!r} "
                        f"and never need to change it")
    p.set_defaults(func=cmd_intake)

    p = sub.add_parser(
        "export", help="write a fragment: an excerpt others can read",
        description="Write a fragment -- a self-contained excerpt of an "
                     "archive (whole sessions, single refs, or a "
                     "collection) that someone else can 'receive' or "
                     "'adopt' into their own archive.")
    p.add_argument("archive", help="registered archive nickname, or a literal path")
    p.add_argument("dest", help="directory to create")
    p.add_argument("--session", action="append", type=_run_id_arg,
                   help="a whole session (repeatable)")
    p.add_argument("--ref", action="append",
                   help="a single file, e.g. S-26-0012/raw.csv (repeatable)")
    p.add_argument("--collection", help="everything in a collection")
    p.add_argument("--exclude-foreign", action="store_true",
                   help="list, but do not embed, data belonging to other archives")
    p.add_argument("--dry-run", action="store_true", help="show what would be written, without writing it")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser(
        "merge", help="merge an intake archive into a standard one",
        description="Merge every session from an intake archive into a "
                     "standard archive, then lock the intake archive "
                     "against further writes (see 'unlock').")
    p.add_argument("source", help="the intake archive")
    p.add_argument("dest", help="the standard archive")
    p.add_argument("--dry-run", action="store_true", help="show what would be merged, without merging it")
    p.add_argument("--no-verify", action="store_true",
                   help="skip re-hashing each file after copying")
    p.add_argument("--no-lock", action="store_true",
                   help="leave the intake archive writable afterwards")
    p.add_argument("--repair", action="store_true",
                   help="fix broken same-archive refs that have exactly one "
                        "candidate (--dry-run first to see them)")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser(
        "adopt", help="copy sessions out of a fragment into your archive",
        description="Copy sessions from a received fragment into your own "
                     "standard archive, the receiving-end counterpart to "
                     "'export'.")
    p.add_argument("source", help="the fragment")
    p.add_argument("dest", help="your standard archive")
    p.add_argument("--session", action="append", help="only these sessions")
    p.add_argument("--dry-run", action="store_true", help="show what would be adopted, without adopting it")
    p.add_argument("--no-verify", action="store_true", help="skip re-hashing each file after copying")
    p.set_defaults(func=cmd_adopt)

    p = sub.add_parser(
        "receive", help="file a fragment someone sent you",
        description="File a fragment someone sent you into "
                     "$NEBULA_HOME/fragments/<their-user>/<archive>, so it "
                     "can be browsed or 'adopt'ed from a known place.")
    p.add_argument("source", help="the fragment directory")
    p.add_argument("--home", help="override NEBULA_HOME")
    p.add_argument("--overwrite-foreign", action="store_true",
                   help="replace differing copies instead of keeping what is here")
    p.add_argument("--dry-run", action="store_true", help="show what would be filed, without filing it")
    p.set_defaults(func=cmd_receive)

    p = sub.add_parser(
        "prune", help="delete a merged intake archive",
        description="Delete an intake archive after it has been merged. "
                     "Refuses if any session was never merged, unless "
                     "--force.")
    p.add_argument("archive", help="the intake archive to delete")
    p.add_argument("--force", action="store_true",
                   help="delete even if some sessions were never merged")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser(
        "unlock", help="let a merged intake archive be written to again",
        description="Undo the write-lock 'merge' placed on an intake "
                     "archive after merging it, so it can be written to "
                     "again. A second merge afterwards could feed the "
                     "destination data the first merge never saw.")
    p.add_argument("archive", help="the intake archive to unlock")
    p.set_defaults(func=cmd_unlock)

    p = sub.add_parser(
        "scan", help="discover archives under NEBULA_HOME",
        description="Scan $NEBULA_HOME (and its fragments/ subtree) for "
                     "directories containing an archive.yaml, and register "
                     "any that are not already known. Convention discovers; "
                     "the registry still resolves.")
    p.add_argument("--home", help="override NEBULA_HOME for this scan")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser(
        "register", help="add an archive to this machine's registry.yaml",
        description="Add an archive to this machine's registry "
                     "(~/.nebula/registry.yaml), so it can be addressed by "
                     "a short nickname instead of its full path. The "
                     "registry entry is keyed by that nickname, which "
                     "defaults to the name the archive declares for "
                     "itself in its own archive.yaml.")
    p.add_argument("root", nargs="?", help="the archive's directory (must "
                                "contain an archive.yaml); omit with "
                                "--remove/--prune")
    p.add_argument("nickname", nargs="?",
                   help="registry key to file it under, overriding the "
                        "name it declares for itself (normally unnecessary "
                        "-- only needed if that name is already taken by a "
                        "different archive, or you would rather call it "
                        "something else)")
    p.add_argument("--git-org", help="GitHub org/user hosting this archive's repos")
    p.add_argument("--user", help="who owns this archive, for nebula:// URIs "
                                  "(omit for your own archives)")
    p.add_argument("--remove", metavar="NAME",
                   help="forget an archive: any name it answers to, "
                        "including the one 'nebula archives' shows. Removes "
                        "every registry entry pointing at it; its files are "
                        "untouched")
    p.add_argument("--prune", action="store_true",
                   help="remove every registered archive whose location "
                        "no longer exists on disk")
    p.set_defaults(func=cmd_register)

    # Assets get a nested subparser rather than the flat `asset-commit`
    # spelling used elsewhere: there are enough verbs that flattening them
    # would double the top-level command list for one noun.
    p = sub.add_parser(
        "asset", help="manage mutable assets (files you keep editing)",
        description="Manage assets: files you keep editing in place (unlike "
                     "the append-only artifacts in a session) with their "
                     "edit history snapshotted according to a size-based "
                     "policy. See the subcommands below.")
    asub = p.add_subparsers(dest="asset_cmd", required=True)

    def _asset_parser(name, help_text, description=None):
        q = asub.add_parser(name, help=help_text, description=description or help_text)
        q.add_argument("archive", help="registered archive nickname, or a literal path")
        return q

    q = _asset_parser("import", "bring file(s) under management as assets",
                      "Bring one or more existing files under asset "
                      "management: they are copied in and get an id, a "
                      "snapshot policy, and (going forward) versioned "
                      "history.")
    q.add_argument("files", nargs="+", help="file(s) to import")
    q.add_argument("--as", dest="dest_name", help="store under a different name")
    q.add_argument("--policy", choices=ASSET_POLICIES,
                   help="snapshot policy (default: auto, from the size ladder)")
    q.add_argument("--from", dest="origin", help="free-text note on where it came from")
    q.add_argument("--derived-from", nargs="*", dest="derived_from",
                   help="ref(s) this asset was derived from -- capture this now, "
                        "it cannot be reconstructed later")
    q.add_argument("--move", action="store_true", help="move instead of copy")
    q.set_defaults(func=cmd_asset_import)

    q = _asset_parser("ls", "list assets", "List every managed asset, its policy, size, and snapshot count.")
    q.add_argument("--policy", choices=ASSET_POLICIES,
                   help="only assets whose effective policy is this")
    q.add_argument("--sort", choices=("recent", "name", "size"), default="recent",
                   help="sort order (default: recent)")
    q.set_defaults(func=cmd_asset_ls)

    q = _asset_parser("show", "show one asset in full",
                      "Show everything recorded about one asset: its "
                      "policy, size, origin, and snapshot history.")
    q.add_argument("asset_id", type=_asset_id_arg,
                   help="asset id -- AF-26-0017, or 0017 for the current year")
    q.set_defaults(func=cmd_asset_show)

    q = _asset_parser("path", "print an asset's path on disk (for opening it)",
                      "Print an asset's path on disk, so it can be piped "
                      "into another command or opened directly.")
    q.add_argument("asset_id", type=_asset_id_arg,
                   help="asset id -- AF-26-0017, or 0017 for the current year")
    q.set_defaults(func=cmd_asset_path)

    q = _asset_parser("commit", "save the asset's current bytes as a snapshot",
                      "Save the asset's current bytes on disk as a new "
                      "version in its history, regardless of the automatic "
                      "snapshot policy.")
    q.add_argument("asset_id", type=_asset_id_arg,
                   help="asset id -- AF-26-0017, or 0017 for the current year")
    q.add_argument("-m", "--message", dest="note",
                   help="why this version is worth keeping")
    q.add_argument("--force", action="store_true",
                   help="snapshot even past the size ceiling, or re-store "
                        "bytes already stored")
    q.set_defaults(func=cmd_asset_commit)

    q = _asset_parser("history", "list an asset's stored versions",
                      "List every version an asset has stored, most recent "
                      "first.")
    q.add_argument("asset_id", type=_asset_id_arg,
                   help="asset id -- AF-26-0017, or 0017 for the current year")
    q.set_defaults(func=cmd_asset_history)

    q = _asset_parser("policy", "show or change one asset's snapshot policy",
                      "Show, or override, one asset's snapshot policy and "
                      "retention limits -- otherwise inherited from the "
                      "archive's size-based defaults.")
    q.add_argument("asset_id", type=_asset_id_arg,
                   help="asset id -- AF-26-0017, or 0017 for the current year")
    q.add_argument("policy", nargs="?", choices=ASSET_POLICIES,
                   help="new policy to set (omit to just show the current one)")
    q.add_argument("--period-days", type=int,
                   help="gap between periodic snapshots (-1 to use the archive default)")
    q.add_argument("--max-snapshots", type=int,
                   help="retained snapshot count (-1 to use the archive default)")
    q.add_argument("--max-snapshot-bytes", type=int,
                   help="retained snapshot bytes (-1 to use the archive default)")
    q.set_defaults(func=cmd_asset_policy)

    q = _asset_parser("scan", "reconcile assets with what is on disk",
                      "Reconcile one or every asset's record against the "
                      "bytes actually on disk -- picks up hand-made edits "
                      "and applies the snapshot policy to them.")
    q.add_argument("asset_id", nargs="?", type=_asset_id_arg,
                   help="limit to one asset (default: all)")
    q.set_defaults(func=cmd_asset_scan)

    p = sub.add_parser(
        "whoami", help="show or set your nebula user name (used in URIs)",
        description="Show your local nebula user identity (the value@authority "
                     "used as the owner segment of nebula:// URIs), or set "
                     "it with --set.")
    p.add_argument("--set", dest="set_user", metavar="NAME",
                   help="set the local user name, as value@authority "
                        "(0000-0003-2885-4801@orcid.org, you@github.com, "
                        "you@your-institution.edu)")
    p.set_defaults(func=cmd_whoami)

    p = sub.add_parser(
        "default", help=f"show or set the archive {DEFAULT_ARCHIVE_TOKEN} refers to",
        description=f"With no argument, show which archive {DEFAULT_ARCHIVE_TOKEN} "
                     f"currently means. With one, set it -- then any command "
                     f"that takes an archive accepts {DEFAULT_ARCHIVE_TOKEN} "
                     f"in place of typing its name.")
    p.add_argument("archive", nargs="?", help="registered archive nickname "
                                              "or declared name to make the default")
    p.set_defaults(func=cmd_default)

    p = sub.add_parser(
        "uri", help="print the nebula:// URI for a session, file, "
                    "collection or asset",
        description="Print the fully-qualified nebula:// URI for something "
                     "in an archive -- the spelling to paste into a paper, "
                     "an issue or a colleague's inbox. Given a URI instead "
                     "of an archive, it resolves it against this machine "
                     "and says where it landed. The URI goes to stdout and "
                     "everything else to stderr, so it can be captured in a "
                     "script.")
    p.add_argument("target", help="archive nickname, a literal path, or a "
                                  "nebula:// URI to resolve")
    p.add_argument("run_id", nargs="?", type=_run_id_arg,
                   help="session id -- S-26-0012, or 0012 for the current year")
    p.add_argument("file", nargs="?",
                   help="artifact filename within that session")
    p.add_argument("--collection", metavar="NAME",
                   help="a collection instead of a session")
    p.add_argument("--asset", metavar="ID", type=_asset_id_arg,
                   help="an asset instead of a session")
    p.add_argument("--json", action="store_true",
                   help="print the URI and its caveats as JSON")
    p.set_defaults(func=cmd_uri)


    args = parser.parse_args(argv)
    _resolve_reuse_session_shortcut(args)
    args.func(args)


def _resolve_reuse_session_shortcut(args) -> None:
    """Expand S! to a real run_id, once, right after parsing.

    run_id reaches each command through a different path from there -- a
    direct SQL lookup in cmd_show, _find_session_dir in
    cmd_annotate/cmd_hold, a bare string handed straight to nebula.manual
    in others -- so this is the one place that can resolve it for every
    command without editing each of them individually.
    """
    run_id = getattr(args, "run_id", None)
    if not run_id or run_id.strip().upper() != REUSE_SESSION_TOKEN:
        return
    archive_text = getattr(args, "archive", None) or getattr(args, "target", None)
    if not archive_text:
        return
    root, _ = _resolve_archive_cli(archive_text)
    from nebula.session_select import reuse_candidate

    got = reuse_candidate(root)
    if got is None:
        err(f"{REUSE_SESSION_TOKEN} needs an open/today/held session to "
            f"reuse, and this archive has none right now -- start one, or "
            f"pass a real session id")
        sys.exit(1)
    args.run_id = got


if __name__ == "__main__":
    main()
