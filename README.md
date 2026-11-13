# nebula

A lightweight provenance-and-organization layer for measurement scripts,
analysis code, and the data they produce. Built for the case where you
have many small measurement sessions across possibly-related projects,
and want to be able to answer "what produced this file, and what did it
depend on" months later without a rigid, ever-breaking folder taxonomy.

## Core ideas

- **Sessions, not projects.** Each unit of work gets a folder,
  `S-XXXX`, filed under `<archive_root>/<year>/<month>/`. The bare numeric
  ID carries no date info (the folder location does), so cross-refs stay
  short: `S-0152/diode.graf`, not `2026-04-11_S-0152/diode.graf`.
- **Per-artifact sidecars, not one folder-level metadata file.** Every
  data file gets a `<filename>.meta.json` recording which script/commit
  produced it and what it was derived from. This means one folder can
  legitimately hold output from several script versions or several
  scripts entirely (e.g. a raw oscilloscope dump and its later `.graf`
  conversion), without the metadata becoming ambiguous about which claim
  applies to which file.
- **`session.yaml` is the one human-edited file** — tags, description,
  open/closed status. Everything else is machine-written and atomic.
- **A session's fixed guarantee is the date it was started, not
  single-writer exclusivity.** Several scripts can pile related
  measurements into one day's session for readability: appending is
  allowed while a session is still open, *and* to any session created
  today even if a previous script already closed it (that just reopens it
  and flips the status back to open). The one thing kept frozen is a
  session **closed on a previous day** — reopening one takes a deliberate
  `nebula.reopen()` (or the picker's `/reopen <id> --force`), so you can't
  silently rewrite last week's record by reflex.
- **Multiple independent archives** (e.g. a postdoc data archive and a
  separate personal/startup archive) can cross-reference each other via a
  small registry (`~/.nebula/registry.yaml`) and an `archive|session/file`
  ref syntax.
- **The SQLite index is disposable, and keeps itself current.** Every row
  is a copy of something in a `session.yaml` or `*.meta.json`; the
  filesystem is the source of truth, and deleting `index.db` costs
  nothing. Readers call `index.ensure_fresh()`, which compares a cheap
  stat signature per session and re-indexes only what changed -- so a
  crashed run, a hand-edited sidecar or a session synced in from another
  machine is picked up without anyone remembering to rebuild. Paths are
  stored relative to the archive root, so an archive (index included) can
  be moved between machines.

## Quick example

```python
import nebula

with nebula.session("postdoc") as s:
    scope_data = acquire()
    with s.artifact("scope_trace_raw.csv",
                    inputs={"bias_current_mA": {"start": 0, "stop": 10, "step": 0.5}},
                    tags=["RP23D"]) as fn:
        save_csv(scope_data, fn)
    run_id = s.id
# session closes here.
```

The session picker runs first, and only *then* — if a new session is
actually being made — are you asked for its tags and description. Pass
`tags=`/`description=` to answer in advance, or `ask=False` to never be
asked. `artifact_tags=[...]` is the other kind: it tags every file the
session writes, whether the session is new or appended to.

`s.artifact()` is the front door: it hands you a path, then writes the
sidecar when the block exits, and refuses to finish if no file appeared.
`s.artifact_path()` + `s.write_meta_for()` do the same job in two steps,
for when a library insists on opening the file itself. See
`examples/ex3_provenance.py` for the full set of things either one can
record.

Tags and comments on a file (`tags=`, `comment=`, `s.annotate(...)`) are
the *mutable* layer — the same field `nebula annotate` edits and
`nebula search "user_tag:..."` reads. They deliberately do not go in the
sidecar, which records what happened and is never rewritten.

A later, separate script step in the *same session* (e.g. a conversion
pass, or a second related measurement) uses `append_to` / passes
`run_id=` instead of leaving the `with` block. This works whether the
session is still open or was already closed earlier the same day:

```python
with nebula.session("postdoc", run_id="S-0300") as s:  # today's session, open or closed
    graf_data = convert(s.artifact_path("scope_trace_raw.csv"))
    save_graf(graf_data, s.artifact_path("raw.graf"))
    s.write_meta_for("raw.graf", derived_from=["scope_trace_raw.csv"])
```

If the target session was closed on a *previous* day, `append_to` refuses
it. Either reopen it deliberately with `nebula.reopen("postdoc", "S-0300")`
if you really mean to extend it, or start a new session and link back with
`related_runs` / `derived_from` instead
(`s.write_meta_for("raw.graf", derived_from=["postdoc|S-0300/scope_trace_raw.csv"])`).

Calling `nebula.session(...)` with **no** `run_id` pops an interactive CLI
picker listing the sessions you can append to (today's, plus anything
still open), so you can add to a run in progress or type `/new` to start
fresh. Pass `new_session=True` to skip the prompt and always start clean.

Choosing `/new` then asks for the session's tags and description, since
that is the only outcome in which they mean anything — an existing
session already has its own. Passing `tags=`/`description=` and then
picking an existing session says so rather than discarding them silently.
Nothing is ever prompted in a non-interactive run.

### Holding a session open across midnight

A run of related measurements sometimes spans midnight, but each script
invocation closes the session on exit — and a session closed on a
*previous* day is frozen. A **hold** keeps a session appendable regardless
of date until it expires or you release it, independent of its open/closed
status:

```
nebula hold <archive> S-0300 2h     # hold for 2 hours, then exit
nebula hold <archive> S-0300        # hold until you stop the command (Ctrl-C)
nebula release <archive> S-0300     # clear the hold  (alias: nebula close)
```

The hold is recorded in `session.yaml`, so it survives across separate
script runs (and reboots). `nebula show` / `nebula ls` flag a held session,
and it shows up in the interactive picker even after its start day. The
same thing is available programmatically as `nebula.hold(archive, run_id,
seconds=...)` and `nebula.release(archive, run_id)`.

### Manual operations: importing, editing, and checking data

Not all data comes from a tracked script — a coworker emails you a dataset,
or you export a file from an instrument by hand. Bringing files in through
nebula (rather than a bare `cp`) writes a proper sidecar with **honest
`external` provenance** (a free-text origin, the importing user, and a
sha256), so a hand-added file is a first-class citizen, not an orphan:

```
nebula import <archive> S-0300 report.csv --from "emailed by Jane 2026-07-01"
nebula import-new <archive> a.csv b.csv --tags shared --description "coworker dataset"
nebula reconcile <archive> [S-0300]    # adopt files you already copied in by hand
```

Editing existing data is soft and audited. Deletes move the file (and its
sidecar) to a `.trash/` inside the session — nothing is hard-removed — and
every change is logged to the session's `history`. Deletes refuse to break
a `derived_from` link unless you `--force`:

```
nebula rm <archive> S-0300 bad.csv --reason "failed calibration"
nebula replace <archive> S-0300 raw.csv rescanned.csv --reason "rescan"
nebula rm-session <archive> S-0300 --reason "duplicate"   # whole folder -> archive .trash/
```

Because the filesystem is the source of truth and can be edited outside
nebula, `nebula check` (fsck) verifies an archive is internally consistent
and **suggests the command to fix each problem it finds**. It reports
orphans, sidecars whose artifact is gone (and vice-versa), **sha256 drift**,
unreadable sidecars / `session.yaml`, dangling or self-referential
`derived_from`, dangling `related_runs`, `run_id`/folder mismatches, invalid
status, garbled holds, duplicate ids, and (as info) cross-archive refs it
can't reach. It exits non-zero if any *error*-level problem is found:

```
$ nebula check <archive>
[error] checksum_mismatch S-0001/raw.csv: sha256 314cbe44... != recorded 7a8988e9...
    fix: if the edit was intentional: 'nebula reseal <archive> S-0001 raw.csv'; otherwise restore the original bytes
[error] orphan S-0001/notes.dat: file has no sidecar
    fix: nebula reconcile <archive> S-0001
```

`nebula reseal <archive> <run_id> <file>` re-records an artifact's checksum
from its current bytes — the blessed fix when a checksum mismatch is an
edit you meant to make.

All of these are also available programmatically: `nebula.import_file`,
`import_new`, `adopt_file`, `delete_file`, `replace_file`, `reseal`,
`delete_session`, `find_orphan_files`, and `nebula.check_archive`.

### Nebula Navigator (GUI)

A Finder-like browser over an archive. Instead of raw files it shows one
*box* per logical artefact, with **DATA** and **META** slots so a missing
half of the pair (an orphan file or a stray sidecar) is obvious at a glance.
The left column lists sessions and flags any with problems.

The Navigator is a **native desktop app** built with [Tauri](https://tauri.app),
living in [`navigator-tauri/`](navigator-tauri/README.md). It is not a Python
entry point: it ships as a self-contained `.app`/`.dmg` with a frozen Python
bridge inside, so the machine running it needs neither Python nor `nebula`
installed.

```
cd navigator-tauri
./build-sidecar.sh     # freeze the Python bridge (needs pyinstaller)
npm run build          # produces .app / .dmg
```

See [`navigator-tauri/README.md`](navigator-tauri/README.md) for the
development loop and prerequisites.

The GUI uses `nebula` purely as a library: `nebula.navigator.model` is the
toolkit-independent data layer, and `nebula.navigator.api` exposes it over
line-delimited JSON on stdin/stdout. Neither imports a GUI toolkit, so both
stay unit-testable without a display, and the archive logic is shared with
the CLI rather than duplicated. Edit actions (reconcile, reseal, replace,
delete) hang off the same manual-ops API.

Reading the index, and checking for crashed/abandoned sessions:

```python
from nebula import index

conn = index.open_fresh("postdoc")   # sweeps for changes, then opens
stale = index.flag_stale_open_sessions(conn)

index.rebuild("postdoc")             # full rebuild, rarely needed
index.pending_changes("postdoc")     # what a sweep would do, without doing it
index.status("postdoc")              # size, session count, schema, seals
```

The Navigator can show all of this: `Archive ▸ Inspect index…` opens a
read-only browser over the index's own tables, and a session's info pane
compares its live signature with the indexed one.

A sweep costs one `scandir` per session and reads no file contents. On a
very large archive, a finished year can be **sealed** so it is skipped
entirely:

```python
index.seal_year("postdoc", 2025)     # refuses the current year, or open sessions
```

A seal is a claim, not a lock: nothing prevents a file under a sealed year
from changing, and if one does the index will not notice -- that is the
cost being traded for the speed. `nebula check` verifies every seal, and
reports a mismatch with both ways out (re-seal, or unseal).

Cross-archive reference, once both archives are registered:

```python
s.add_related_run("postdoc|S-0300/diode.graf")
```

## Multi-machine / multi-archive setup

Every session call (`nebula.session`, `nebula.new`, `nebula.append_to`,
`nebula.reopen`) takes an `archive` argument, and its **type** decides how
it's resolved:

- Pass a **`str`** and it's treated as a nickname registered in
  `~/.nebula/registry.yaml` (or `$NEBULA_REGISTRY`) — looked up via
  `nebula register <root> [nickname]`. A nickname is purely local: it
  lives only in that file, and is not the same thing as the archive's own
  declared name in its `archive.yaml` (see "Where archives live" below).
  Unknown nicknames raise `KeyError` immediately rather than silently
  creating a folder somewhere unexpected.
- Pass a **`Path`** and it's used as a literal filesystem root, no
  registry involved — useful for scratch/ad hoc archives you don't want
  to register.

```python
with nebula.session("postdoc") as s:
    ...
```

This is what makes multi-machine setups painless: if `postdoc` lives at
a different mount point on your desktop vs. your laptop, you register it
once per machine and every script that says `nebula.session("postdoc", ...)`
just works, unmodified, on either. The CLI is more lenient than the
Python API — a bare string is tried against the registry first and
falls back to being treated as a literal path, so `nebula ls postdoc`
and `nebula ls /some/scratch/dir` both work from the terminal.

## Layout

An archive is browsable by hand -- four entries at the root, no hidden
directories, and no month nesting:

```
<archive>/
    archive.yaml            # per-archive settings (optional)
    index.db                # rebuildable, self-refreshing cache
    code/                   # captured source (blobs + manifests)
    collections/            # one YAML per collection (optional)
    saved-searches/         # one YAML per saved search (optional)
    data/
        2026/
            S-26-0001/      # session id carries its own two-digit year
            S-26-0002/
        2025/
            .year-seal.yaml # optional: "this year is finished" (see seal)
        2025/
            S-25-0184/
```

Session numbering restarts each year, which is what lets the CLI take a
bare number: `nebula show <archive> 12` resolves to `S-26-0012` against the
current year. `26-0012` works too; a full `S-26-0012` is always accepted.

```
src/nebula/
    refs.py       # Ref dataclass + parse_ref/format_ref (single canonical parser)
    registry.py   # multi-archive registry (~/.nebula/registry.yaml)
    sidecar.py    # atomic JSON sidecar I/O + session.yaml I/O
    session.py    # Session, new()/append_to()/reopen()/session() context manager
    index.py      # SQLite index rebuild (fully regeneratable)
    codestore.py  # content-addressed snapshot of the source that ran (code/)
    collection.py # nestable collections (<archive>/collections/*.yaml)
    views.py      # saved searches (<archive>/saved-searches/*.yaml)
    identity.py   # who you are, for nebula:// URIs
    uris.py       # minting and resolving fully-qualified nebula:// URIs
    archive_id.py # immutable archive ids: the durable half of a URI
    annotations.py # mutable user tags/comments (<session>/annotations.yaml)
    validity.py   # append-only validity status history (<session>/validity.yaml)
    config.py     # per-archive settings (<archive>/archive.yaml)
    graph.py      # upstream()/downstream() provenance traversal, cross-archive aware
    cli.py        # `nebula` command-line tool
    picker.py     # optional PyQt5 session picker (not imported by default)
```

## Overwrite protection

A write that would land on an existing artifact never silently destroys it.
The archive's `on_overwrite` policy decides what happens instead:

| `on_overwrite` | What a colliding write does |
|---|---|
| `duplicate` *(default)* | writes `raw-001.csv` beside `raw.csv`, recording the name that was asked for |
| `overwrite` | replaces the existing file |
| `cancel` | raises `FileExistsError` and writes nothing |

```
nebula config <archive> --on-overwrite duplicate|overwrite|cancel
```

The rename is recorded on the new file's sidecar as `original_name` and
`duplicate_index`, so "this was automatic, and here is what I asked for"
survives in the metadata rather than only in the filename. An unrecognised
policy in `archive.yaml` falls back to `duplicate` rather than being
trusted.

**A rename takes the run's own references with it.** If a run writes
`warm.tome` and then `warm.log` with `derived_from=["warm.tome"]`, and both
were renamed to `-001` because an earlier run had already used those names,
the recorded ref becomes `warm-001.tome`. Without this the ref would name a
file that *does* exist -- the earlier run's -- so nothing would complain
while the lineage quietly pointed at the wrong data. Only bare,
same-session references to names this run actually renamed are redirected;
anything naming another session or archive is written exactly as given.

This applies to `s.artifact()` and to manual imports alike -- a coworker's
second copy of `raw.csv` lands beside the first instead of being refused.
`artifact_path()` stays a pure path helper and is deliberately *not*
overwrite-aware.

Files are listed **newest first** by default. The Navigator's **⇅ Sort**
button re-orders by date, title or file status in either direction, and
filters by status (OK / modified / no metadata / data missing); the choice
is remembered.

In the Navigator, the file browser shows **the name that is really on
disk** (`warm-001.log`) with a `2 of 3` badge for write order -- that is
what you will find in Finder, and what a ref has to name. The sidecar and
details panels lead with **the name that was asked for**, with "stored as
…" beneath, since that is the name in the code that produced it. Hovering
the badge gives whichever half you are not looking at.

## Archive kinds: standard, intake, fragment

All three are the same directory layout. What differs is policy, declared in
`archive.yaml`:

| kind | session ids | merge *from* | merge *into* | writable |
|---|---|---|---|---|
| `standard` | `S-26-0012`, permanent | — | yes (renaming the source) | yes |
| `intake` | `I-26-0012`, **provisional** | yes, renaming | no | yes |
| `fragment` | someone else's, frozen | refused | no | **no** |

`nebula init` writes the whole skeleton — `archive.yaml`, `data/` and
`code/` — and records the archive's rules at creation time. It warns if this
machine has no user name set (`nebula whoami --set <name>`), because the
owner is half of a nebula URI and an archive without one cannot be referred
to unambiguously once a fragment of it leaves the machine.

An **intake archive** is for capturing data somewhere you would not point at
your real archive: a lab bench, an untrusted machine, a laptop with no room.
It is created with a timestamp for a name, which makes that name a
coordinate:

```
nebula intake /media/usb --label scope2      # intake_2026_07_31_190230_scope2
nebula merge intake_2026_07_31_190230_scope2 postdoc --dry-run
nebula merge intake_2026_07_31_190230_scope2 postdoc
nebula prune intake_2026_07_31_190230_scope2
```

Write "saved in `intake_2026_07_31_190230/I-26-0001`" in a paper notebook and
it resolves forever: the merge renames the session to `S-26-0043` and records
the pair on both sides, so no location information is lost across the import.
The `I-` prefix is the standing instruction that a permanent id exists to be
looked up — and an `I-` session found in a standard archive is a merge that
never finished.

A merge carries the whole session, not just its files: sidecars, annotations,
the **captured source** and the **collections** that referenced it. Code needs
no rewriting — a code id is a hash of the bytes, so it means the same thing in
every archive, and a blob already present in the destination is by definition
identical and is skipped. Collections do need rewriting, since they are lists
of references; a collection whose name is already taken is imported under a
suffixed name rather than being merged into, so nothing curated in the
destination silently gains entries. Fragments sitting inside an intake are
reported rather than absorbed — they belong to their authors, under
`$NEBULA_HOME/fragments`.

Merging is careful in five ways that copying files is not: cross-session
`derived_from` refs are rewritten to the new ids; refs that pointed *back* at
the destination collapse to local refs; each session is marked as it lands so
a re-run is a no-op; the intake **locks itself** afterwards (`nebula unlock`
to override), so data written later cannot be mistaken for data already
merged; and `prune` verifies every session actually landed rather than
trusting that lock. Merging into a sealed year is refused.

A **fragment** is an excerpt you hand a colleague. Session ids are kept
exactly, so anything citing them stays valid — which is why a fragment is
never merged and never written to.

```
nebula export postdoc ~/for-jane --collection paper-2026
nebula export postdoc ~/for-jane --ref S-26-0012/fit.png --dry-run
```

Selection reuses collections, since a collection is already a curated set of
sessions and files. Exports close over **lineage** (a figure without its raw
data is a picture, not a reference) and over the **code store**, and they
embed data owned by other archives by default — `--exclude-foreign` lists it
instead. Partial sessions are marked as partial, and anything that will not
resolve in the result is reported.

On the receiving end, fragments are filed by owner, mirroring the URI:

```
nebula receive ~/Downloads/from-john      # -> $NEBULA_HOME/fragments/jane/lab
```

A fragment John forwards may itself contain an excerpt of Jane's archive;
that lands under **Jane**, so the same source archive arriving via two
colleagues ends up in one place. A session already installed with *different*
content is never silently replaced — it is kept and reported
(`--overwrite-foreign` to force).

Referencing a fragment is the light-touch option, but a ref into a folder on
your own disk is not durable provenance. `nebula adopt` takes a copy into
your archive under your own ids, recording the `nebula://` URI it came from,
and refusing to adopt the same session twice:

```
nebula adopt ~/nebula/fragments/grant/postdoc mine --dry-run
```

### Where archives live

`$NEBULA_HOME` (default `~/nebula`) is scanned by `nebula scan` to discover
archives and register what is new. The convention discovers; the registry
still resolves, so an archive on a NAS registered by hand keeps the
nickname and path you gave it. An archive's **name and owner live in its
own `archive.yaml`** and travel with it — `nebula register` keys its
registry entry by that declared name by default, rather than one you
supply, because that is the name its author wrote into refs. A nickname
is a separate, purely local thing: it is how *this machine* addresses the
archive (`nebula ls <nickname>`), and is never read from or written to
the archive itself, so you can call the same archive whatever you like
without disturbing what it calls itself. Two archives claiming one
declared name coexist as `<user>-<name>`; run `nebula archives -l` to see
every nickname registered for each archive, alongside its kind and
settings.

## Refs and nebula URIs

A ref points at an artifact, a session, an archive, a collection or an
asset. There is **one grammar**: `/`-separated segments, where you may drop
a prefix of them and the missing ones mean "here" — an absolute path versus
a relative one:

```
raw.csv                                          this session
S-26-0152                                        this archive
S-26-0152/raw.csv                                this archive
collections/paper-2026                           this archive
assets/AF-26-0017                                this archive
nebula://postdoc~0fe/S-26-0152/raw.csv           another archive of mine
nebula://kai@lab/shared~1a2/S-26-0152/cal.json   someone else's
```

The scheme marks where the path starts:

> `nebula://` whenever you name an archive or a user. Bare when you are
> inside this archive.

Filesystems don't make you write `file:///` for a relative path, and neither
does this — the commonest ref by far is a bare filename in a `derived_from`.
Anything that accepts a ref accepts every spelling, because `refs.py` is the
only parser.

### `label~id`: why a rename doesn't break anything

The archive segment carries a readable **label** and an immutable **id**:

```
nebula://grant@github.com/postdoc~0fe/S-26-1234/artifact.tome
                          ^^^^^^^ ^^^
                          label   id
```

The id is minted once and never changes. **It is what identifies the
archive; the label is decorative and is never compared or resolved on.** So
renaming an archive doesn't dangle a single ref ever written into it — the
old URI still resolves, and asking for the URI again gives you today's
label. Same idea as a Stack Overflow or Notion URL, where the slug is
cosmetic and the id does the work.

```
nebula config postdoc --name thesis    # safe; existing refs keep resolving
```

An id is a *number* in hex with optional leading zeros, so `0fe`, `00fe` and
`fe` are one id — normalising needs no lookup, and comparing two refs never
touches the disk. It also means ids never have to be lengthened: `0fe` and
`1a2b3c` were always in the same namespace. New archives get 3 characters
and drift wider only if you accumulate thousands. See
`docs/uri-grammar.md`.

Archive names may not contain `~` (or `/ \ | : * ? " < >`, whitespace, or
control characters) — checked when you pick one, never when reading an
archive that predates the rule.

### The user segment

Archive names are not globally unique: two colleagues can each keep a
`measurements` archive, and without an owner a ref between them is
ambiguous. Set yours once:

```
nebula whoami --set grant@ncsu.edu        # stored in ~/.nebula/identity.yaml
nebula register /Volumes/kai/arc --user kai@lab
```

`/` separates segments rather than `.` because filenames are full of dots
(`run.2026-07-31.tar.gz`) — a dot could not tell the last two components
apart. Segments therefore may not contain `/`, enforced at parse time.

Full URIs work in **every** relational context: `derived_from`,
`related_runs`, and collection entries. A cross-archive ref keeps its owner
and its id all the way down — in the stored ref, in the index, and through
provenance traversal.

Refs written in the old `postdoc|S-26-0152/raw.csv` spelling are still read,
and rewritten to the new form the next time anything reformats them.

### Getting one

`nebula uri` mints the URI for anything an archive holds, and resolves one
back to a path on this machine:

```
nebula uri postdoc S-26-0152 raw.csv   # -> nebula://grant@ncsu.edu/postdoc~0fe/S-26-0152/raw.csv
nebula uri postdoc S-26-0152           # the whole session
nebula uri postdoc --collection paper-2026
nebula uri postdoc --asset AF-26-0017
nebula uri nebula://kai@lab/shared~1a2/S-26-0152/cal.json   # where did that land here?
```

The URI alone goes to **stdout** and everything else (kind, path, caveats)
to **stderr**, so it can be captured: `URI=$(nebula uri postdoc 152 raw.csv)`.
`nebula show` and `nebula ls` also take a URI wherever they take an archive.

In the Navigator, right-click any session, artifact, collection or asset →
**Get URI**.

Without the Navigator GUI installed (a headless machine, an SSH session),
`nebula browse` is the other way to poke around and grab one: a `cd`/`ls`
-style shell over an archive's sessions, collections and assets.

```
$ nebula browse postdoc
/postdoc> ls
    1. collections/
    2. assets/
    3. S-26-0152  2026-04-11  [closed ]  RP23D  scope sweep
/postdoc> cd 3
/postdoc/S-26-0152> show -u -t
    1. raw.csv                        me@repo@a1b2c3d4
        uri: nebula://grant@ncsu.edu/postdoc~0fe/S-26-0152/raw.csv
        tags: RP23D
/postdoc/S-26-0152> reveal 1        # or: open 1 / open raw.csv
/postdoc/S-26-0152> cd ../../assets
/postdoc/assets> cd AF-26-0017
/postdoc/assets/AF-26-0017> uri
nebula://grant@ncsu.edu/postdoc~0fe/assets/AF-26-0017
```

`cd` moves between archives, sessions, and the `collections/`/`assets/`
sibling namespaces (multi-segment paths and `..` chains both work, e.g.
`cd ../../assets`); `show`/`info` take the same `-u`/`-t`/`-l`/`-c` flags
as `nebula show` (`-c`: comment); `open`/`reveal` hand a file to the OS
default app or the file manager; `copy` puts its URI on the clipboard
(`copy 7 --path` for the on-disk path instead); `annotate` edits
tags/comments without leaving the shell. Type `help` for the full
command list.

**Any name can be a ref, not just a local one.** Everywhere a name is
expected (`cd`, `show`, `info`, `open`, `reveal`, `uri`, `copy`), you can
paste anything `nebula` itself would recognize as a ref instead of a bare
local name -- at any level of brevity, and from anywhere in the archive,
not only while looking at the exact thing it names:

```
/postdoc/S-26-0001> cd S-26-0002              # a bare session id works
/postdoc/S-26-0002> cd S-26-0152/raw.csv      # another session's file, from here
/postdoc/S-26-0152> info nebula://kai@lab/shared~1a2/S-26-0002/cal.json
/postdoc/S-26-0152> copy A!/S-26-0002/raw.csv --path   # the default archive
```

`S-26-0152/raw.csv` is the exact spelling a `search` hit or a
`derived_from` line prints back, and `A!/...` reaches into whatever
archive `nebula default` points at without leaving the current one.
`cd` on a ref lands at the session it names (a URI can't cd into a
specific file, only the session holding it); the other commands act on
the file itself.

**TAB-completion understands all of this too**, not just local names --
it resolves whatever's typed so far (`A!/S-26-01`, a bare `S-26-`, a
session/file shorthand) the same way the command itself would, and
offers what comes next at that exact point, including mid-word after a
partial filename (`A!/S-26-0152/pump_<TAB>`).

**`search`** takes `--tag`/`--comment` to print that under each hit, and
a trailing `| text` narrows the results afterward the way grep would --
useful after a tag search turns up more than you wanted:

```
/postdoc> search --tag RP23D | s21
```

**Every listing is numbered**, and anywhere a name is expected you can
type the number instead -- `show 1`, `cd 3`, `copy 1 --path`,
`annotate 1 --add-tags foo` -- so a long filename or run id never has to
be typed out. A number refers to whatever the most recent `ls`/`show`
actually printed; moving around with `cd` doesn't itself refresh it.
URIs and tags are coloured throughout the CLI (`nebula show`,
`nebula ls`, `browse`, ...) to stand out at a glance; colour is skipped
automatically when output isn't a real terminal (piped, redirected,
`NO_COLOR` set), so scripts see plain text exactly as before.

### Shortcuts: A! and S!

Two tokens are recognized everywhere an archive or session id is
accepted, on the command line and inside `browse`:

- **`A!`** means "the archive `nebula default` points at" -- set it once,
  then skip typing the archive name every time:
  ```
  nebula default postdoc      # A! now means postdoc
  nebula show A! S-26-0152
  nebula browse A!
  ```
- **`S!`** means "the session `nebula.session(archive, reuse=True)` would
  use" -- the most recent open/today/held session, so you don't have to
  look up today's run id by hand:
  ```
  nebula show postdoc S!
  nebula annotate A! S! --add-tags reviewed
  ```
  in `browse`, the same works as `cd S!`. If the archive has no
  open/today/held session, `S!` fails loudly rather than guessing.

And a script tells you as it saves:

```
saved raw.csv
  uri:        nebula://grant@ncsu.edu/postdoc~0fe/S-26-0152/raw.csv
  path:       ~/nebula/postdoc/data/2026/S-26-0152/raw.csv
  size:       2.4 MB   sha256 81bf9fa83c6f…
  session:    S-26-0152 — gain vs pump power
  tags:       ruby, twpa
  inputs:     gain=10, pump_dBm=-12
```

Turn it off per artifact (`s.artifact("x.csv", announce=False)`), per
session (`nebula.session(..., announce=False)`), or process-wide with
`NEBULA_ANNOUNCE=0` — worth setting in your own test suite.

### How unique is it, really?

Exactly as unique as its **owner**. `grant@local` — or a bare `grant`, which
reads as the same thing — is a name two people can both have, so nebula says
so rather than implying otherwise: `nebula uri` warns on stderr, the
Navigator dialog shows the caveat beside the URI, and a save in an archive
with no owner at all prints the *compact ref* instead of inventing one.
Picking a real authority (`--set 0000-0003-2885-4801@orcid.org`,
`--set you@github.com`, `--set you@your-institution.edu`) is what makes the
warnings go away, and nothing else does. Nebula still verifies nothing —
see `docs/identity-trust-roadmap.md`.

## Collections and saved searches

Sessions are time buckets and a ref is a (session, filename) pair, so
*moving* files into topic folders would break provenance. Collections are
the alternative: they point at things instead of holding them, so a file can
be in five collections at once and nothing on disk moves.

```
<archive>/collections/paper-2026.yaml
<archive>/saved-searches/needs-attention.yaml
```

One file per collection, so they can be added, removed, versioned and mailed
to a colleague individually. Entries are ordinary refs — files, whole
sessions, other collections (nesting), or `nebula://` URIs into someone
else's archive:

```yaml
name: paper-2026
title: Figures for the 2026 paper
entries:
  - ref: S-26-0031/raw.tome
    note: the good warm-up run
  - ref: S-26-0034
  - ref: collections/rp23d-campaign      # names may contain spaces
  - ref: nebula://kai@lab/shared~1a2/S-26-0002/cal.json
```

Nesting is by *reference*, so one collection can sit in several parents —
which means cycles are possible. `add` refuses to create one, and `show`
detects any made by hand rather than looping. Deleting a collection never
deletes what it points at, and membership is stored only in the collection,
never on the member.

```
nebula collection <archive> new paper-2026 --title "Figures"
nebula collection <archive> add paper-2026 S-26-0031/raw.tome --note "the good run"
nebula collection <archive> add paper-2026 collections/rp23d-campaign
nebula collection <archive> show paper-2026        # resolved tree
nebula collection <archive> list | rm | remove
```

`nebula search` walks every session in an archive and matches artefacts
against a query -- the same one the Navigator GUI's search bar takes, since
both call `search_items`. A query is clauses, ANDed by whitespace (or combined explicitly, below):

| clause | matches |
|---|---|
| `word` | case-insensitive substring, in any enabled field (unchanged from before) |
| `'word'` | exact match of the whole field value, case-insensitive |
| `"word"` | exact match of the whole field value, case-sensitive |
| `'wo*d'`, `"wo?d"` | same, but `*`/`?` are glob wildcards inside the quotes |
| `field:term` | scope any of the above to one field, e.g. `tag:'twpa*'` |
| `type:csv`, `type:csv,h5` | file extension (whole-extension, case-insensitive; wildcards ok; also `ext:`/`filetype:`) |
| `date:A:B` | created between A and B, inclusive; either end may be empty |
| `a && b`, `a \|\| b`, `!a`, `( )` | and / or / not / grouping; `&&` binds tighter than `\|\|`; whitespace means `&&` |

Date endpoints are `YYYY/MM/DD` (or `-`, optionally `THH:MM`), `today`,
`yesterday`, `now`, with offsets `-5d`, `-3h`, `+1w` (units `s m h d w mo y`;
`mo`/`y` are 30/365 days). A day endpoint covers the whole day, so
`date:today-5d:today` is the last five days through the end of today, and
`date:now-3h:now` is the last three hours.

So an unquoted `twpa-v6` still substring-matches, `"twpa-v6"` matches only
that exact tag, and `"twpa*"` (or `'twpa*'`, case-insensitively) reaches
both `twpa-v6` and `twpa-v7` deliberately, via the wildcard. Recognised
field names: `filename`/`file`/`name`, `tag`/`tags`, `origin`/`source`,
`session`/`run`/`run_id`, `user_tag`/`user_tags`, `comment`/`comments`; an
explicit `field:` clause is checked regardless of which fields are enabled.
Quote the whole query at the shell so its inner quotes survive, e.g.
`nebula search postdoc "tag:'twpa*'"`.

```
nebula search postdoc diode csv               # AND of two substrings
nebula search postdoc "tag:'twpa-v6'"          # exact tag, case-insensitive
nebula search postdoc 'tag:"twpa*"'            # case-sensitive prefix wildcard
nebula search postdoc "(tag:'TWPA*' && filename:'MP24B_*.py') || date:2026/09/12:today"
nebula search postdoc "type:csv && date:now-3h:now"
```

**Saved searches** are the computed counterpart — a stored query that
answers itself, holding exactly the arguments `search_items` takes:

```
nebula view <archive> save needs-attention --query "drift" --fields filename,user_tags
nebula view <archive> run needs-attention
nebula view <archive> list | rm
```

`nebula check` reports collection entries pointing at something missing as
**info**, and separates "gone from this archive" from "that archive isn't
mounted here".

## User tags and comments

Two kinds of metadata, deliberately kept apart:

| | Recorded at creation | Added later |
|---|---|---|
| Where | `session.yaml` tags, `*.meta.json` sidecars | `annotations.yaml` |
| What | provenance, checksums, inputs, session tags | your tags + one comment |
| Who writes it | nebula, automatically | you, whenever you like |
| Mutable? | **no** — a claim about the run | yes, on a whim |

Annotating never modifies a sidecar or `session.yaml`. Both sessions and
individual artifacts can carry user tags and a comment:

```yaml
# <session>/annotations.yaml
version: 1
session:
  tags: [thesis-ch3]
  comment: |
    Warm-up drifted for the first 20 min.
artifacts:
  vccs_warm_up.tome:
    tags: [shows-drift, paper:2026]
    comment: the run that showed the phenomenon
```

The point is finding things later: tags are short and searchable, the
comment is long-form and less convenient to search but says whatever you
need it to.

**Tag rules.** Outer whitespace is stripped and internal runs collapse to a
single space. Case is preserved (`RP23D` stays `RP23D`). Colons, hyphens
and underscores are all valid, so namespaced tags like `paper:2026` and
`rp23-warmup` work. Commas, newlines and tabs are rejected — a comma is
the separator wherever tags are typed. Duplicates are dropped.

```
nebula annotate <archive> <run_id> [file] --add-tags "a,b" --comment "..."
nebula annotate <archive> <run_id> [file] --set-tags "" --rm-tags "a"
nebula annotate <archive> <run_id>                       # show, change nothing
```

Omit `file` to annotate the session itself. In the Navigator, both panels
have a **Your notes** editor, and the search options gain *Your tags* and
*Your comments* checkboxes. `nebula check` reports (as info, not an error)
annotations naming a file that is no longer in the session — a comment
outliving its file is worth knowing about, but deleting it would break
restoring that file from `.trash/`.

Concurrency is intentionally simple: atomic write-then-replace, and
last-write-wins between machines. Two people annotating the same session
through a syncing folder at the same moment will lose one side's edit.

## Validity status

Sometimes a flaw turns up after the data are archived and cited. Deleting
the files would break every URI in your notebook, and lose a record of what
the failure looked like. Instead, flag them. Each artifact has one of four
fixed levels:

| Level | Meaning | Example |
|---|---|---|
| 0 `normal` | the default; no indicator shown | |
| 1 `warning` | a caveat | "not sure this ran at the right temperature" |
| 2 `error` | a known error, some data still usable | "first 3 points are wrong because of X" |
| 3 `critical` | do not use | "wrong conditions recorded, true ones unknown" |

Every change needs a reason. It is **appended** to `<session>/validity.yaml`
with who made it and when, and nebula never rewrites or removes earlier
entries. To clear a flag, set `normal` with a reason, and the old warning
stays in the history. This file is kept apart from `annotations.yaml` on
purpose: annotations are freely rewritten, and an audit trail should not be.
Renaming a file carries its history with it.

```
nebula validity <archive> <run_id>                         # flagged files + history
nebula validity <archive> <run_id> a.csv b.csv --set error --reason "..."
nebula validity <archive> <run_id> --all --set warning     # prompts for the reason
nebula validity <archive> --search "tag:rig-b date:2026-11-03" --set critical
```

Changing several files asks for confirmation first (`--yes` skips it, and is
required when not running in a terminal). `nebula show` and `nebula search`
print a `[WARNING]`/`[ERROR]`/`[CRITICAL]` badge and colour the filename.
In searches, `validity:error` (or `validity:2`) matches on status, and
`!validity:normal` finds everything flagged. A bare word like `error` does
not match on status.

In the Navigator, flagged files show a status chip ahead of their tags, and
the filename is amber (warning) or red (error, critical). Click the chip, use
the **Validity** button, or right-click a selection and choose **Set validity
status…** to see the history or record a change for one file or many.

## Captured source code

Git records *which commit* a script ran at; it cannot record what ran when
the working tree was dirty — and in practice most real runs are dirty. So
every save also snapshots the first-party source behind it into a
content-addressed store, **in addition to** the usual
`repo`/`commit`/`dirty`/`entry_point` fields:

```
<archive>/.code/blobs/<aa>/<bb>/<sha256>            one copy per file version
<archive>/.code/manifests/<aa>/<bb>/<sha256>.json   {entry, files: {path: blob}}
```

The sidecar carries one short id (`produced_by.code`), plus per-repo git
state for every repo that contributed code (`produced_by.repos`). Because
a manifest is hashed over its own content, a run whose code is unchanged
reuses the same id and writes **nothing** — storage tracks how often your
code changes, not how often you run it.

What gets captured: the entry script, plus every already-imported module
that lives in a git repo and isn't stdlib/site-packages. Nebula's own
package is deliberately excluded — it is the instrument, not the
experiment. Files over `code_max_file_bytes` are skipped.

The file is optional — a missing `<archive>/archive.yaml` means defaults.
Inspect or change it with `nebula config`:

```
nebula config <archive>                          # show effective settings
nebula config <archive> --capture-code false     # write archive.yaml
nebula config <archive> --max-file-bytes 500000
nebula config <archive> --auto-index false       # let readers refresh the index instead
```

| setting | default | what it does |
|---|---|---|
| `on_overwrite` | `duplicate` | what a colliding write does |
| `capture_code` | `true` | snapshot first-party source on every save |
| `code_max_file_bytes` | 1 MB | per-file ceiling for that snapshot |
| `auto_index` | `true` | re-index a session in `index.db` as it closes |

`auto_index` is only an optimisation: with it off, `index.ensure_fresh()`
finds the same change on the next read. Turn it off if the index lives on
storage slow enough that closing a session shouldn't touch it.

`NEBULA_CAPTURE_CODE=0` overrides the file for a single run; `nebula
config` reports when that is in effect and never writes the override into
the archive.

To get the code back, the Navigator's **Restore files…** button (under
*Captured source*) writes a snapshot out as a directory tree at the
original repo-relative paths, plus a `SNAPSHOT.txt` naming the entry point
and the repos involved. Restores never overwrite: a second restore of the
same snapshot lands beside the first. `nebula check` reports
dangling code refs and missing blobs; `nebula gc` sweeps snapshots no
sidecar references — dry-run by default, and it treats trashed sessions as
live so a restore stays honest.

## CLI

```
nebula init <root> [--kind standard|intake] [--name N] [--register]
           [--on-overwrite P] [--capture-code true|false] [--auto-index true|false]
nebula intake <parent> [--label L]                 # timestamped capture archive
nebula export <archive> <dest> [--collection C] [--session S] [--ref R] [--dry-run]
nebula merge <intake> <standard> [--dry-run] [--no-verify] [--no-lock]
nebula adopt <fragment> <standard> [--session S] [--dry-run]
nebula receive <fragment> [--overwrite-foreign] [--dry-run]
nebula prune <intake> [--force]                    # delete a fully-merged intake
nebula unlock <intake>                             # write to it again after a merge
nebula scan [--home DIR]                           # discover archives under NEBULA_HOME
nebula rebuild <archive>                           # rebuild the index from sidecars
nebula index <archive> [--rebuild]                 # index status + freshness sweep
nebula seal <archive> <year> [--force]             # declare a year finished (sweeps skip it)
nebula unseal <archive> <year>                     # go back to checking it every time
nebula ls <archive> [--tag T] [--status S] [--today]
nebula show <archive> <run_id> [-u/--uri] [-t/--tag] [-l/--long] [-c/--comment]
                                                   # full detail incl. derived_from graph;
                                                   # -u/-t/-l/-c add per-artifact URI/tags/
                                                   # sha256+size/comment
nebula browse [archive [run_id]]                   # interactive cd/ls-style shell (no GUI needed)
nebula upstream <archive> <run_id> <file>          # trace an artifact back to its inputs
nebula downstream <archive> <run_id> <file> [--also-search ARCHIVE ...]
nebula stale <archive> [--hours N]                 # find abandoned "open" sessions
nebula archives [-l]                               # list registered archives
                                                   # (-l: kind, aliases, settings)
nebula register <root> [nickname] [--git-org ORG] [--user WHO]
nebula register --remove NAME                      # forget an archive (files kept)
nebula whoami [--set NAME]                         # your name in nebula:// URIs
nebula default [<archive>]                         # get/set what A! means (see below)
nebula uri <archive> [<run_id> [<file>]]           # the citable nebula:// URI
nebula uri <archive> --collection NAME | --asset ID
nebula uri nebula://<user>/<archive~id>/...        # ...or resolve one to a path
nebula config <archive> --name NEW                 # rename; refs keep resolving
nebula collection <archive> list|show|new|rename|rm|add|remove
nebula search <archive> [query...] [--fields F,F] [--date-from D] [--date-to D]
                        [--sources script|external|unrecorded ...] [--json]
nebula view <archive> list|save|run|rm             # saved searches
                                                   # (alias: nebula saved-search)
nebula config <archive> [--capture-code B] [--max-file-bytes N] [--on-overwrite P]
nebula hold <archive> <run_id> / nebula release <archive> <run_id>
nebula rm <archive> <run_id> <file> / nebula rm-session <archive> <run_id>
nebula reseal <archive> <run_id> <file>            # re-record a checksum
nebula check <archive> [--no-checksums]            # fsck, incl. dangling code refs
nebula gc <archive> [--delete] [--ignore-trash]    # sweep unreferenced captured code
```

`<archive>` is any name the archive answers to — the name it declares for
itself (what `nebula archives` prints), a registry nickname, its immutable
id, or a literal path. Where two different archives share a declared name,
the command says so and asks you to use a nickname rather than picking one.

`downstream` only searches archives you tell it to (via `--also-search`),
since a derived artifact could in principle live in any registered archive
and scanning all of them by default would be expensive and surprising.

## Design notes

- [docs/relational-data-roadmap.md](docs/relational-data-roadmap.md) —
  parked design work on surfacing relationships (`derived_from`,
  `related_runs`, transitive lineage) and a calendar/timeline view.
- [docs/navigator-install-and-build.md](docs/navigator-install-and-build.md) —
  installing Rust, Node/npm and Tauri's system deps, and building the
  Navigator from source.

## Status

Core session/sidecar/ref/index/graph logic is implemented and covered by
43 unit tests (ref parsing, session lifecycle, git provenance capture
against a real repo, index rebuild, single- and cross-archive graph
traversal, registry-name resolution, registry persistence). The CLI has
been smoke-tested end to end against a real archive, including the new
str-name-vs-Path resolution. The interactive terminal session picker
(`nebula.session_select`) is covered by its own tests.

