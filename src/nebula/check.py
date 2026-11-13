"""
Archive integrity check (fsck) and the reference-scanning helpers that the
delete guards share.

Everything here reads the filesystem directly -- the sidecars and
session.yaml files, never the index -- because this is exactly the tool you
reach for when you suspect the archive has been mucked with by hand and the
index might be stale or lying. It answers:

  - which files have no sidecar (orphans)?
  - which sidecars point at a file that's gone?
  - which files no longer match the sha256 their sidecar recorded (drift)?
  - which derived_from / related_runs refs point at something missing?
  - which session folders are missing session.yaml, or share an id?

The same derived_from scan powers delete_file/delete_session's "is anything
still pointing at this?" guard (see manual.py).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from nebula import annotations, validity
from nebula.registry import get_registry, resolve_archive
from nebula.session import DATA_DIR, HOLD_FOREVER, _ID_RE, orphan_artifacts_in
from nebula.sidecar import (
    SESSION_FILE,
    SIDECAR_SUFFIX,
    _ref_from_dict,
    read_session_yaml,
    read_sidecar,
    sha256_file,
    sidecar_path_for,
)

_VALID_STATUS = {"open", "closed", "crashed"}


@dataclass
class CheckIssue:
    kind: str
    session: Optional[str]
    file: Optional[str]
    detail: str
    fix: Optional[str] = None       # suggested remediation (often a nebula command)
    severity: str = "error"         # "error" (a real inconsistency) | "info" (FYI)

    def __str__(self) -> str:
        where = self.session or "-"
        if self.file:
            where = f"{where}/{self.file}"
        return f"[{self.severity}] {self.kind} {where}: {self.detail}"


def _iter_all_session_dirs(archive_root: Path) -> Iterator[Path]:
    """Every session folder under data/, regardless of whether it has a
    session.yaml (so missing-yaml folders are still visited). Everything
    else at the archive root -- code/, .trash, index.db -- is skipped by
    construction, since sessions only live under data/<year>/."""
    data = Path(archive_root) / DATA_DIR
    for year in sorted(data.iterdir()) if data.is_dir() else []:
        if not year.is_dir() or not year.name.isdigit():
            continue
        for d in sorted(year.iterdir()):
            if d.is_dir() and _ID_RE.match(d.name):
                yield d


def _read_sidecars(session_dir: Path):
    """Yield (artifact_filename, SidecarMeta) for each sidecar in a session
    folder (top level only -- trashed files under .trash are excluded)."""
    for sc in sorted(session_dir.glob(f"*{SIDECAR_SUFFIX}")):
        artifact = sc.name[: -len(SIDECAR_SUFFIX)]
        try:
            meta = read_sidecar(session_dir / artifact)
        except Exception:
            continue
        yield artifact, meta


# ---------------------------------------------------------------------
# Reference scans (also used by the delete guards)
# ---------------------------------------------------------------------

def _local_ref_test(archive_root: Path, label: Optional[str]):
    """A predicate: does this ref point into the archive at archive_root?

    A bare ref (no archive) always does. A qualified one does when it names
    this archive -- by id when both sides carry one, since that survives a
    rename, else by name. Scripts commonly write fully qualified refs
    ("arch_postdoc_2026~676|S-26-0003/x.HDF5") even to their own archive,
    so treating every qualified ref as foreign hides real dependents.
    `label` is None when the caller passed a path rather than a registered
    name; archive.yaml's own name is used then.
    """
    from nebula import archive_id as archive_id_mod
    from nebula.config import read_settings

    try:
        settings = read_settings(Path(archive_root), apply_env=False)
        my_id, my_names = settings.id, {label, settings.name}
    except Exception:           # noqa: BLE001 -- fall back to the label alone
        my_id, my_names = None, {label}
    my_names.discard(None)

    def is_local(ref) -> bool:
        if ref.archive is None and ref.archive_id is None:
            return True
        if ref.archive_id and my_id:
            return archive_id_mod.same_id(my_id, ref.archive_id)
        return ref.archive in my_names

    return is_local


def dependents_of(archive: "str | Path", run_id: str, filename: str) -> List[str]:
    """Same-archive artifacts whose derived_from points at run_id/filename.
    Scans the filesystem (not the index), so it's trustworthy even when the
    index is stale. Cross-archive dependents can't be found from here."""
    archive_root, label = resolve_archive(archive)
    is_local = _local_ref_test(archive_root, label)
    hits: List[str] = []
    for session_dir in _iter_all_session_dirs(archive_root):
        r = session_dir.name
        for artifact, meta in _read_sidecars(session_dir):
            for ref in meta.derived_from_refs():
                if ref.file != filename or not is_local(ref):
                    continue
                target_session = ref.session or r  # None = same session
                if target_session == run_id:
                    hits.append(f"{r}/{artifact}")
    return hits


def inbound_to_session(archive: "str | Path", run_id: str) -> List[str]:
    """Things in OTHER same-archive sessions that reference this session --
    via an artifact's derived_from or a session's related_runs."""
    archive_root, label = resolve_archive(archive)
    is_local = _local_ref_test(archive_root, label)
    hits: List[str] = []
    for session_dir in _iter_all_session_dirs(archive_root):
        r = session_dir.name
        if r == run_id:
            continue
        for artifact, meta in _read_sidecars(session_dir):
            for ref in meta.derived_from_refs():
                if ref.session == run_id and is_local(ref):
                    hits.append(f"{r}/{artifact} derives from {run_id}/{ref.file}")
        if (session_dir / SESSION_FILE).exists():
            try:
                smeta = read_session_yaml(session_dir)
            except Exception:
                continue
            for rr in smeta.related_run_refs():
                if rr.session == run_id and is_local(rr):
                    hits.append(f"{r} related_run -> {run_id}")
    return hits


# ---------------------------------------------------------------------
# Full integrity check
# ---------------------------------------------------------------------

def check(
    archive: "str | Path",
    *,
    verify_checksums: bool = True,
    archive_label: Optional[str] = None,
) -> List[CheckIssue]:
    """Walk the archive and return every integrity problem found, each with
    a suggested fix. An empty list means the archive is internally
    consistent. `archive_label` is the name to use in suggested commands
    (defaults to the resolved archive name, or "<archive>")."""
    archive_root, resolved = resolve_archive(archive)
    label = archive_label or resolved or "<archive>"
    registry = get_registry()
    issues: List[CheckIssue] = []

    # First pass: inventory what exists, and flag structural problems.
    id_to_dirs: dict = {}
    existing_sessions: set = set()
    existing_files: set = set()  # (run_id, filename)

    for session_dir in _iter_all_session_dirs(archive_root):
        run_id = session_dir.name
        id_to_dirs.setdefault(run_id, []).append(session_dir)
        if not (session_dir / SESSION_FILE).exists():
            issues.append(CheckIssue(
                "missing_session_yaml", run_id, None,
                f"folder has no {SESSION_FILE}",
                fix=f"restore {SESSION_FILE}, or move the folder out of the archive"))
            continue
        existing_sessions.add(run_id)
        for entry in sorted(session_dir.iterdir()):
            if entry.is_file() and not entry.name.startswith(".") \
                    and entry.name != SESSION_FILE \
                    and not entry.name.endswith(SIDECAR_SUFFIX):
                existing_files.add((run_id, entry.name))

    for run_id, dirs in id_to_dirs.items():
        if len(dirs) > 1:
            issues.append(CheckIssue(
                "duplicate_id", run_id, None,
                f"{len(dirs)} folders share this id: {[str(d) for d in dirs]}",
                fix="renumber or remove the extra folder(s)"))

    # Second pass: per-session content checks.
    for session_dir in _iter_all_session_dirs(archive_root):
        run_id = session_dir.name
        if not (session_dir / SESSION_FILE).exists():
            continue

        smeta = None
        try:
            smeta = read_session_yaml(session_dir)
        except Exception as e:
            issues.append(CheckIssue(
                "unreadable_session_yaml", run_id, None, str(e),
                fix=f"fix the YAML syntax in {run_id}/{SESSION_FILE}"))

        if smeta is not None:
            issues.extend(_check_session_meta(run_id, smeta, label))

        # Artifacts with no sidecar.
        for orphan in orphan_artifacts_in(session_dir):
            issues.append(CheckIssue(
                "orphan", run_id, orphan.name, "file has no sidecar",
                fix=f"nebula reconcile {label} {run_id}"))

        # Every sidecar: parse it, then check its artifact + refs.
        for sc in sorted(session_dir.glob(f"*{SIDECAR_SUFFIX}")):
            artifact = sc.name[: -len(SIDECAR_SUFFIX)]
            try:
                meta = read_sidecar(session_dir / artifact)
            except Exception as e:
                issues.append(CheckIssue(
                    "unreadable_sidecar", run_id, artifact,
                    f"can't parse sidecar: {e}",
                    fix=f"fix the JSON in {run_id}/{artifact}{SIDECAR_SUFFIX}"))
                continue

            artifact_path = session_dir / artifact
            if not artifact_path.is_file():
                issues.append(CheckIssue(
                    "missing_artifact", run_id, artifact,
                    "sidecar exists but the artifact file is gone",
                    fix=(f"recover it from {run_id}/.trash/, or run "
                         f"'nebula rm {label} {run_id} {artifact}' to clear the stray sidecar")))
                continue
            if verify_checksums and meta.sha256:
                actual = sha256_file(artifact_path)
                if actual != meta.sha256:
                    issues.append(CheckIssue(
                        "checksum_mismatch", run_id, artifact,
                        f"sha256 {actual[:12]}... != recorded {meta.sha256[:12]}...",
                        fix=(f"if the edit was intentional: 'nebula reseal {label} {run_id} "
                             f"{artifact}'; otherwise restore the original bytes")))
            # Iterate the raw entries, not derived_from_refs(): an asset
            # edge carries the sha and fidelity it was pinned at, which a
            # Ref cannot hold, and it must not reach _check_ref -- that
            # would read the asset's *label* as a same-session filename
            # and report a dangling ref for a perfectly good link.
            for entry in meta.derived_from:
                if entry.get("asset"):
                    issues.extend(_check_asset_ref(
                        archive_root, entry, run_id, artifact, label))
                    continue
                issues.extend(_check_ref(
                    _ref_from_dict(entry), kind="derived_from", run_id=run_id,
                    file=artifact,
                    existing_sessions=existing_sessions, existing_files=existing_files,
                    registry=registry, label=label, archive_root=archive_root))
            issues.extend(_check_code_ref(
                archive_root, meta.produced_by.code, run_id, artifact, label))

        # Annotations naming files that aren't here (renamed, trashed, or
        # never existed). Info, not error: a comment outliving its file is
        # worth knowing about but is not corruption, and deleting it would
        # break restoring the file from .trash.
        for name in annotations.annotated_files(session_dir):
            if not (session_dir / name).is_file():
                issues.append(CheckIssue(
                    "annotation_without_file", run_id, name,
                    "annotations.yaml has notes for a file that is not in this session",
                    fix=(f"restore the file, or drop the entry from "
                         f"{session_dir / annotations.ANNOTATIONS_FILE}"),
                    severity="info"))

        # Same for validity history. Kept, never pruned: the log is an
        # audit trail, and the file may come back from .trash.
        for name in validity.tracked_files(session_dir):
            if not (session_dir / name).is_file():
                issues.append(CheckIssue(
                    "validity_without_file", run_id, name,
                    "validity.yaml has status history for a file that is not "
                    "in this session",
                    fix=("restore the file; the history is kept on purpose "
                         "and is safe to leave"),
                    severity="info"))

        # Session-level related_runs.
        if smeta is not None:
            for rr in smeta.related_run_refs():
                issues.extend(_check_ref(
                    rr, kind="related_run", run_id=run_id, file=None,
                    existing_sessions=existing_sessions, existing_files=existing_files,
                    registry=registry, label=label, archive_root=archive_root))

    issues.extend(_check_assets(archive_root, label))
    issues.extend(_check_collections(archive_root, label))
    issues.extend(_check_year_seals(archive_root, label))
    issues.extend(_check_owner(archive_root, label))
    return issues


def _check_owner(archive_root: Path, label: str) -> List[CheckIssue]:
    """An owner that names no authority, and so is not globally unique.

    Info, never an error: a bare name is a perfectly good way to work
    alone, and every archive created before the value@authority convention
    has one. What it cannot do is survive leaving this machine -- two
    people can both be "grant", and a ref into either archive is then
    ambiguous. See docs/identity-trust-roadmap.md.

    Deliberately says nothing about *verification*: a qualified owner is
    not checked either, and reporting only the unqualified ones would
    imply the rest had been.
    """
    from nebula import identity
    from nebula.config import archive_identity

    owner = (archive_identity(archive_root) or {}).get("user") or ""
    if not owner:
        return [CheckIssue(
            "no_owner", None, None,
            "this archive declares no owner, so a nebula:// ref into it "
            "cannot name whose archive it is",
            fix=f"nebula whoami --set <you@authority>, then nebula config {label}",
            severity="info")]

    ident = identity.parse_identity(owner)
    if ident.explicit and not ident.is_local:
        return []

    return [CheckIssue(
        "unqualified_owner", None, None,
        f"owner {owner!r} names no authority, so it is unique to this "
        f"machine only -- it reads as {ident.qualified}",
        fix=f"nebula whoami --set {ident.value}@your-institution.edu "
            f"(or @orcid.org, @github.com), then nebula config {label}",
        severity="info")]


def _check_year_seals(archive_root: Path, label: str) -> List[CheckIssue]:
    """Sealed years that no longer match what their seal claims.

    A seal is the one place nebula takes something on trust: freshness
    sweeps skip a sealed year instead of looking at it. That trust is only
    reasonable if something eventually checks, and this is that something.

    A mismatch may be innocent -- a deliberate repair to an old session
    would do it -- but it is still a real inconsistency between a recorded
    claim and what is on disk, and it leaves the index quietly ignoring
    that year, so it reports as an error with both ways out: re-seal to
    accept the new state, or unseal to go back to checking it.
    """
    from nebula import index as index_mod

    out: List[CheckIssue] = []
    for seal in index_mod.sealed_years(archive_root):
        got = index_mod.verify_year_seal(archive_root, seal["year"])
        if got["ok"]:
            continue
        out.append(CheckIssue(
            "year_seal_mismatch", None, None,
            f"{got['detail']}; the index skips this year while it is sealed",
            fix=(f"if the change was intended: 'nebula seal {label} {seal['year']} "
                 f"--force'; to go back to checking it every time: "
                 f"'nebula unseal {label} {seal['year']}'")))
    return out


def _check_collections(archive_root: Path, label: str) -> List[CheckIssue]:
    """Collection entries that point at something missing.

    Info, not error: a collection is a pointer list, so a dangling entry
    costs nothing and may just mean a colleague's archive isn't mounted
    right now. Unreachable *other* archives are reported separately from
    things that are genuinely gone here.
    """
    from nebula import collection as collection_mod

    out: List[CheckIssue] = []
    for coll in collection_mod.list_all(archive_root):
        for entry in coll.entries:
            got = collection_mod.resolve_entry(archive_root, entry)
            if got["exists"]:
                continue
            kind = ("unresolvable_collection_entry" if not got["resolved"]
                    else "dangling_collection_entry")
            out.append(CheckIssue(
                kind, None, None,
                f"collection {coll.name!r} lists {entry.ref!r}: "
                f"{got['note_error'] or 'not found'}",
                fix=(f"'nebula collection remove {label} {coll.name} {entry.ref}', "
                     f"or restore what it points at"),
                severity="info"))
    return out


def _check_code_ref(archive_root: Path, code: Optional[str], run_id: str,
                    artifact: str, label: str) -> List[CheckIssue]:
    """Verify a captured-source reference: the manifest must exist, and so
    must every blob it lists. A half-collected code store is worse than
    none -- it claims the source is recoverable when it isn't."""
    if not code:
        return []
    from nebula import codestore

    manifest = codestore.read_manifest(archive_root, code)
    if manifest is None:
        return [CheckIssue(
            "dangling_code_ref", run_id, artifact,
            f"produced_by.code points at manifest {code[:12]}..., which is not in "
            f"the code store",
            fix="restore it from a backup, or accept the source snapshot is lost")]

    missing = [key for key, blob in (manifest.get("files") or {}).items()
               if not codestore.blob_path(archive_root, blob).is_file()]
    if missing:
        shown = ", ".join(sorted(missing)[:3])
        more = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
        return [CheckIssue(
            "missing_code_blob", run_id, artifact,
            f"code manifest {code[:12]}... lists {len(missing)} file(s) whose bytes "
            f"are missing: {shown}{more}",
            fix="restore the .code store from a backup; 'nebula gc' may have been "
                "run with a sidecar temporarily absent")]
    return []


def _check_asset_ref(archive_root: Path, entry: dict, run_id: str,
                     artifact: str, label: str) -> List[CheckIssue]:
    """Verify one derived_from edge that points at an asset.

    Note what is deliberately *not* checked: whether the asset's bytes
    still match the sha recorded here. They usually will not, and that is
    the entire point -- the asset has been edited since. What matters is
    that the version this artifact was built from is still identifiable,
    and recoverable if it claimed to be.
    """
    from nebula import assets, assetstore

    asset_id = entry.get("asset")
    out: List[CheckIssue] = []
    try:
        meta = assets.read_asset(archive_root, asset_id)
    except assets.AssetError:
        return [CheckIssue(
            "dangling_asset_ref", run_id, artifact,
            f"derived_from points at asset {asset_id}, which is not in this archive",
            fix=f"restore the asset, or drop the ref from "
                f"{run_id}/{artifact}{SIDECAR_SUFFIX}")]

    sha = entry.get("sha256")
    if entry.get("fidelity") == "pinned" and sha:
        if not assetstore.blob_path(archive_root, sha).is_file():
            out.append(CheckIssue(
                "missing_asset_blob", run_id, artifact,
                f"derived_from claims asset {asset_id} @ {sha[:12]}... is pinned, "
                f"but its bytes are not in the store",
                fix="restore the blob store from a backup, or re-pin with "
                    f"'nebula asset commit {label} {asset_id}' if the bytes "
                    f"still exist elsewhere"))
    elif not sha:
        # An unpinned, unhashed edge names an asset but no version of it.
        # Not corruption -- and the user may have chosen it -- but it is
        # the one case where the link says less than it appears to.
        out.append(CheckIssue(
            "unpinned_asset_ref", run_id, artifact,
            f"derived_from names asset {asset_id} without recording which "
            f"version was used",
            fix=f"nebula asset commit {label} {asset_id}  (pins future refs)",
            severity="info"))
    return out


def _check_assets(archive_root: Path, label: str) -> List[CheckIssue]:
    """Check the asset tree.

    Drift is never reported here. An asset whose bytes no longer match its
    recorded sha256 is an asset someone edited, which is what assets are
    for -- reporting it would recreate exactly the nagging that sessions'
    reseal loop imposes and that assets exist to escape.
    """
    from nebula import assets, assetstore

    out: List[CheckIssue] = []
    root = assets.assets_root(archive_root)
    if not root.is_dir():
        return out

    for asset_id in assets.list_assets(archive_root):
        adir = assets.asset_dir(archive_root, asset_id)
        if not (adir / assets.ASSET_FILE).is_file():
            out.append(CheckIssue(
                "orphan_asset_dir", None, asset_id,
                f"asset directory has no {assets.ASSET_FILE}",
                fix=f"restore the record, or move {adir} out of the archive"))
            continue
        try:
            meta = assets.read_asset(archive_root, asset_id)
        except assets.AssetError as e:
            out.append(CheckIssue(
                "unreadable_asset", None, asset_id, str(e),
                fix=f"fix the JSON in {adir / assets.ASSET_FILE}"))
            continue

        if assets.live_file(archive_root, asset_id) is None:
            out.append(CheckIssue(
                "missing_asset_file", None, asset_id,
                f"asset record exists but its file is gone (last known: "
                f"{meta.name or '?'})",
                fix=f"restore the file into {adir}, or remove the asset"))

        # A retained snapshot claims its bytes are recoverable. An evicted
        # one does not, so a missing blob there is expected, not a fault.
        for snap in meta.snapshots:
            if snap.pending_gc:
                continue
            if not assetstore.blob_path(archive_root, snap.sha256).is_file():
                out.append(CheckIssue(
                    "missing_asset_blob", None, asset_id,
                    f"snapshot {snap.sha256[:12]}... ({snap.at}) is retained but "
                    f"its bytes are not in the store",
                    fix="restore the blob store from a backup"))

        # A file whose name has drifted from the record is not an error --
        # the id still identifies it -- but until a scan the index and any
        # display are showing a stale label.
        live = assets.live_file(archive_root, asset_id)
        if live is not None and meta.name and live.name != meta.name:
            out.append(CheckIssue(
                "unscanned_asset_rename", None, asset_id,
                f"file is named {live.name!r} but the record says {meta.name!r}",
                fix=f"nebula asset scan {label} {asset_id}",
                severity="info"))
    return out


def _check_session_meta(run_id, smeta, label) -> List[CheckIssue]:
    out = []
    if smeta.run_id != run_id:
        out.append(CheckIssue(
            "id_mismatch", run_id, None,
            f"session.yaml run_id is {smeta.run_id!r} but the folder is {run_id!r}",
            fix=f"set 'run_id: {run_id}' in {run_id}/{SESSION_FILE}, or rename the folder"))
    if smeta.status not in _VALID_STATUS:
        out.append(CheckIssue(
            "invalid_status", run_id, None,
            f"status {smeta.status!r} is not one of {sorted(_VALID_STATUS)}",
            fix=f"set a valid status in {run_id}/{SESSION_FILE}"))
    if smeta.hold_until and smeta.hold_until != HOLD_FOREVER:
        try:
            datetime.datetime.fromisoformat(smeta.hold_until)
        except (ValueError, TypeError):
            out.append(CheckIssue(
                "garbled_hold_until", run_id, None,
                f"hold_until {smeta.hold_until!r} is neither {HOLD_FOREVER!r} nor an ISO timestamp",
                fix=f"nebula release {label} {run_id}"))
    return out


def _check_ref(ref, *, kind, run_id, file, existing_sessions, existing_files,
               archive_root=None,
               registry, label) -> List[CheckIssue]:
    """Verify one derived_from / related_run ref. Same-archive refs are
    checked against what exists; cross-archive refs are reported as info
    (we can't verify another archive's contents from here)."""
    out: List[CheckIssue] = []
    dangling = "dangling_derived_from" if kind == "derived_from" else "dangling_related_run"

    if ref.archive is not None:
        cfg = registry.try_get(ref.archive)
        if cfg is None or not cfg.root.exists():
            out.append(CheckIssue(
                "unresolved_cross_archive_ref", run_id, file,
                f"{kind} points into archive {ref.archive!r}, which isn't "
                f"registered/mounted here -- not verified",
                fix=f"nebula register {ref.archive} <root>  (so check can verify it)",
                severity="info"))
        return out

    target_session = ref.session or run_id

    if kind == "derived_from" and ref.file == file and target_session == run_id:
        out.append(CheckIssue(
            "self_reference", run_id, file,
            "derived_from lists the file itself",
            fix=f"remove the self-reference from {run_id}/{file}{SIDECAR_SUFFIX}"))
        return out

    if ref.file is None:
        if target_session not in existing_sessions:
            out.append(CheckIssue(
                dangling, run_id, file,
                f"{kind} points at missing session {target_session}",
                fix=f"restore session {target_session}, or drop the ref"))
    elif (target_session, ref.file) not in existing_files:
        # A rename is not damage: the session records what the file is
        # called now, so the ref still resolves. Reporting it would train
        # people to ignore dangling_ref, which is the one issue that must
        # stay believable.
        renamed = _renamed_to(archive_root, target_session, ref.file) \
            if archive_root is not None else None
        if renamed and (target_session, renamed) in existing_files:
            out.append(CheckIssue(
                "renamed_ref", run_id, file,
                f"{kind} names {target_session}/{ref.file}, which was renamed "
                f"to {renamed}; the session's rename log still resolves it",
                fix=f"optional: rewrite the ref to {target_session}/{renamed}",
                severity="info"))
        else:
            out.append(CheckIssue(
                dangling, run_id, file,
                f"{kind} points at missing {target_session}/{ref.file}",
                fix=(f"restore {target_session}/{ref.file} (check {target_session}/.trash/), "
                     f"or drop the ref")))
    return out


def _renamed_to(archive_root: Path, run_id: str, filename: str):
    """What `filename` in `run_id` is called now, per its rename log."""
    from nebula.manual import current_name
    from nebula.session import _find_session_dir

    session_dir = _find_session_dir(archive_root, run_id)
    return current_name(session_dir, filename) if session_dir else None
