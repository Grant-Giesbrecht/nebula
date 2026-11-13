"""
Validity status: warning/error/critical flags on artefacts, kept as an
append-only history with a required reason.
"""
import pytest
import yaml

import nebula
from nebula import manual, transfer, validity
from nebula.check import check
from nebula.cli import main
from nebula.navigator import api, model
from nebula.session import orphan_artifacts_in


def _archive(tmp_path):
    archive = tmp_path / "archive"
    s = nebula.new(archive, description="one", tags=["rig-b"])
    for name in ("sweep.csv", "fit.png", "notes.txt"):
        with s.artifact(name) as fn:
            fn.write_text("x")
    s.close()
    return archive, s


# --- the module ---------------------------------------------------------

def test_unflagged_artifact_is_normal(tmp_path):
    _, s = _archive(tmp_path)
    cur = validity.current(s.path, "sweep.csv")
    assert cur["level"] == 0 and cur["status"] == "normal"
    assert validity.history(s.path, "sweep.csv") == []


def test_set_appends_history_and_latest_wins(tmp_path):
    _, s = _archive(tmp_path)
    validity.set_validity(s.path, "sweep.csv", "warning", "temp unsure", by="g")
    validity.set_validity(s.path, "sweep.csv", 2, "first 3 points bad", by="g")
    validity.set_validity(s.path, "sweep.csv", "normal", "re-checked: fine", by="g")

    hist = validity.history(s.path, "sweep.csv")
    assert [e["status"] for e in hist] == ["warning", "error", "normal"]
    assert [e["reason"] for e in hist] == ["temp unsure", "first 3 points bad",
                                           "re-checked: fine"]
    assert all(e["at"] and e["by"] == "g" for e in hist)
    # Clearing does not erase anything -- it is just the latest entry.
    assert validity.current(s.path, "sweep.csv")["level"] == 0
    assert validity.statuses(s.path)["sweep.csv"]["level"] == 0


def test_reason_is_required(tmp_path):
    _, s = _archive(tmp_path)
    with pytest.raises(validity.ValidityError, match="reason"):
        validity.set_validity(s.path, "sweep.csv", "error", "   ")
    assert not validity.validity_path(s.path).exists()


@pytest.mark.parametrize("text,level", [
    ("0", 0), ("ok", 0), ("Warn", 1), ("warning", 1), ("2", 2), ("err", 2),
    ("critical", 3), ("CRIT", 3), (3, 3),
])
def test_parse_level(text, level):
    assert validity.parse_level(text) == level


@pytest.mark.parametrize("bad", ["4", "bogus", -1, 7, True, None])
def test_parse_level_rejects(bad):
    with pytest.raises(validity.ValidityError):
        validity.parse_level(bad)


def test_refuses_to_write_over_a_corrupt_log(tmp_path):
    _, s = _archive(tmp_path)
    path = validity.validity_path(s.path)
    path.write_text("artifacts: [this is: not: valid")
    with pytest.raises(validity.ValidityError, match="will not write"):
        validity.set_validity(s.path, "sweep.csv", "error", "x")
    # Reading stays tolerant, and the bad file is left exactly as it was.
    assert validity.read_validity(s.path) == {}
    assert path.read_text() == "artifacts: [this is: not: valid"


def test_unknown_hand_written_fields_survive_an_append(tmp_path):
    _, s = _archive(tmp_path)
    validity.set_validity(s.path, "sweep.csv", "error", "a", by="g")
    raw = yaml.safe_load(validity.validity_path(s.path).read_text())
    raw["artifacts"]["sweep.csv"][0]["ticket"] = "LAB-12"
    validity.validity_path(s.path).write_text(yaml.safe_dump(raw))
    validity.set_validity(s.path, "sweep.csv", "critical", "b", by="g")
    raw = yaml.safe_load(validity.validity_path(s.path).read_text())
    assert raw["artifacts"]["sweep.csv"][0]["ticket"] == "LAB-12"
    assert len(raw["artifacts"]["sweep.csv"]) == 2


def test_validity_file_is_not_an_artifact(tmp_path):
    _, s = _archive(tmp_path)
    validity.set_validity(s.path, "sweep.csv", "error", "x")
    names = [it.name for it in model.list_items(s.path)]
    assert "validity.yaml" not in names
    assert all(p.name != "validity.yaml" for p in orphan_artifacts_in(s.path))


# --- rename / check / transfer ------------------------------------------

def test_rename_carries_the_history(tmp_path):
    root = tmp_path / "arc"
    transfer.init_archive(root, kind="standard", name="arc", user="g@ncsu.edu")
    s = nebula.new(root, description="raw")
    with s.artifact("raw.csv") as fn:
        fn.write_text("x")
    s.close()
    validity.set_validity(s.path, "raw.csv", "critical", "house fire")
    manual.rename_file(root, s.id, "raw.csv", "sweep.csv")
    assert validity.current(s.path, "sweep.csv")["level"] == 3
    assert validity.history(s.path, "raw.csv") == []


def test_check_reports_history_for_a_missing_file_as_info(tmp_path):
    archive, s = _archive(tmp_path)
    validity.set_validity(s.path, "sweep.csv", "error", "x")
    (s.path / "sweep.csv").unlink()
    (s.path / "sweep.csv.meta.json").unlink()
    issues = [i for i in check(archive, verify_checksums=False)
              if i.kind == "validity_without_file"]
    assert len(issues) == 1 and issues[0].severity == "info"


# --- navigator ------------------------------------------------------------

def test_items_carry_their_status(tmp_path):
    archive, s = _archive(tmp_path)
    validity.set_validity(s.path, "fit.png", "warning", "maybe", by="g")
    got = {it.name: api._item_to_dict(it) for it in model.list_items(s.path)}
    assert got["fit.png"]["validity"] == 1
    assert got["fit.png"]["validity_status"] == "warning"
    assert got["fit.png"]["validity_reason"] == "maybe"
    assert got["sweep.csv"]["validity"] == 0


def test_set_validity_op_is_batched(tmp_path):
    _, s = _archive(tmp_path)
    targets = [{"session_path": str(s.path), "filename": n}
               for n in ("sweep.csv", "fit.png")]
    res = api.dispatch("set_validity", {"targets": targets, "level": "error",
                                        "reason": "bad cable"})
    assert [r["ok"] for r in res["results"]] == [True, True]
    assert validity.current(s.path, "fit.png")["status"] == "error"
    hist = api.dispatch("validity_history", {"session_path": str(s.path),
                                             "filename": "fit.png"})
    assert hist["current"]["level"] == 2 and len(hist["history"]) == 1


def test_set_validity_op_rejects_before_writing(tmp_path):
    _, s = _archive(tmp_path)
    targets = [{"session_path": str(s.path), "filename": "sweep.csv"}]
    assert api.dispatch("set_validity", {"targets": targets, "level": "error",
                                         "reason": ""})["error"]
    assert api.dispatch("set_validity", {"targets": targets, "level": "9",
                                         "reason": "x"})["error"]
    assert not validity.validity_path(s.path).exists()


def test_search_validity_field(tmp_path):
    archive, s = _archive(tmp_path)
    validity.set_validity(s.path, "fit.png", "critical", "fire")
    validity.set_validity(s.path, "notes.txt", "warning", "hmm")
    hits = lambda q: sorted(h["item"].name for h in
                            model.search_items(archive, q)["items"])
    assert hits("validity:critical") == ["fit.png"]
    assert hits("validity:3") == ["fit.png"]
    assert hits("!validity:normal") == ["fit.png", "notes.txt"]
    # A bare word does not match the status -- only an explicit field does.
    assert hits("critical") == []


# --- CLI --------------------------------------------------------------------

def test_cli_set_and_show(tmp_path, capsys):
    archive, s = _archive(tmp_path)
    main(["validity", str(archive), s.id, "sweep.csv", "--set", "error",
          "--reason", "first 3 points wrong"])
    assert validity.current(s.path, "sweep.csv")["level"] == 2
    capsys.readouterr()
    main(["validity", str(archive), s.id])
    out = capsys.readouterr().out
    assert "sweep.csv" in out and "[ERROR]" in out and "first 3 points wrong" in out


def test_cli_requires_reason_when_not_interactive(tmp_path, capsys):
    archive, s = _archive(tmp_path)
    with pytest.raises(SystemExit):
        main(["validity", str(archive), s.id, "sweep.csv", "--set", "error"])
    assert not validity.validity_path(s.path).exists()


def test_cli_prompts_for_reason(tmp_path, monkeypatch, capsys):
    archive, s = _archive(tmp_path)
    monkeypatch.setattr("nebula._termui.is_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "typed reason")
    main(["validity", str(archive), s.id, "fit.png", "--set", "warn"])
    assert validity.current(s.path, "fit.png")["reason"] == "typed reason"


def test_cli_batch_needs_yes_when_not_interactive(tmp_path, capsys):
    archive, s = _archive(tmp_path)
    with pytest.raises(SystemExit):
        main(["validity", str(archive), s.id, "--all", "--set", "critical",
              "--reason", "fire"])
    assert not validity.validity_path(s.path).exists()
    main(["validity", str(archive), s.id, "--all", "--set", "critical",
          "--reason", "fire", "--yes"])
    assert {n: v["level"] for n, v in validity.statuses(s.path).items()} == {
        "sweep.csv": 3, "fit.png": 3, "notes.txt": 3}


def test_cli_batch_by_search(tmp_path, capsys):
    archive, s = _archive(tmp_path)
    main(["validity", str(archive), "--search", "type:png,txt",
          "--set", "warning", "--reason", "rig-b drift", "--yes"])
    assert sorted(validity.statuses(s.path)) == ["fit.png", "notes.txt"]


def test_cli_search_and_show_mark_flagged_files(tmp_path, capsys):
    archive, s = _archive(tmp_path)
    validity.set_validity(s.path, "fit.png", "critical", "fire")
    main(["search", str(archive), "fit"])
    assert "[CRITICAL]" in capsys.readouterr().out
    main(["show", str(archive), s.id])
    out = capsys.readouterr().out
    assert "[CRITICAL]" in out and "fire" in out
