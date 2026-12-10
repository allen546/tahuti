"""Tests for the todo ladder: card signals, dropbox evidence, local overrides."""

import json
from datetime import datetime, timedelta
from pathlib import Path

from tahuti.client import _dropbox_evidence
from tahuti.config import (
    DEFAULT_EMPTY_HOMEWORK_PCT,
    AppState,
    ProfileConfig,
    SessionConfig,
    load_state,
    save_profile,
    todo_state_path,
)
from tahuti.task_status import extract_score_percentage
from tahuti.todo import (
    DONE_BUCKET,
    KIND_DROPBOX,
    KIND_PAPER,
    KIND_UNKNOWN,
    PIN_BUCKET,
    classify_task_todo,
    empty_homework_floor,
    evidence_from_detail,
    evidence_is_fresh,
    is_empty_homework_score,
    load_todo_state,
    parse_score_fraction,
    save_todo_state,
    set_override,
    task_evidence,
)

OPEN = {
    "files": 0,
    "dropbox_open": True,
    "late_allowed": True,
    "checked_at": datetime.now().isoformat(timespec="seconds"),
}
CLOSED = {
    "files": 0,
    "dropbox_open": False,
    "late_allowed": False,
    "checked_at": datetime.now().isoformat(timespec="seconds"),
}


# -- score arithmetic ---------------------------------------------------


def test_extract_score_percentage():
    assert extract_score_percentage({"grade_score": "50 / 100 pts"}) == 50.0
    assert extract_score_percentage({"grade_score": "10 / 20 pts"}) == 50.0
    assert extract_score_percentage({"grade_score": "F (40/100)"}) == 40.0
    assert extract_score_percentage({"grade_score": "50%"}) == 50.0
    assert extract_score_percentage({"grade_score": "0 / 0 pts"}) is None
    assert extract_score_percentage({"grade_score": "-"}) is None
    assert extract_score_percentage({"grade_score": "Submitted"}) is None
    assert extract_score_percentage({}) is None


def test_empty_homework_floor_rounds_down():
    # 11 / 23 and 4 / 9 are floor(50%), not a rounded 50% -- an exact-50%
    # signature would miss both.
    assert empty_homework_floor(23) == 11
    assert empty_homework_floor(9) == 4
    assert empty_homework_floor(100) == 50
    assert empty_homework_floor(20) == 10
    assert empty_homework_floor(100, pct=40.0) == 40


def test_parse_score_fraction_and_signature():
    assert parse_score_fraction({"grade_score": "16.75 / 19 pts"}) == (16.75, 19.0)
    assert parse_score_fraction({"grade_score": "Not Assessed Yet"}) is None
    assert parse_score_fraction({"grade_score": "0 / 0 pts"}) is None
    assert parse_score_fraction({}) is None

    assert is_empty_homework_score({"grade_score": "11 / 23 pts"}) is True
    assert is_empty_homework_score({"grade_score": "4 / 9 pts"}) is True
    assert is_empty_homework_score({"grade_score": "50 / 100 pts"}) is True
    # A letter is deliberately not required: only 10 of 190 live tasks carry F,
    # while 56 carry C, D or nothing at all.
    assert is_empty_homework_score({"grade_score": "15 / 30 pts", "grade_letter": ""}) is True
    assert is_empty_homework_score({"grade_score": "40 / 100 pts"}) is False
    assert is_empty_homework_score({"grade_score": "98 / 100 pts"}) is False


# -- the ladder ---------------------------------------------------------


def test_graded_above_floor_is_not_todo():
    task = {"id": "1", "status": "not-submitted", "grade_score": "98 / 100 pts"}
    verdict = classify_task_todo(task, evidence=OPEN)
    assert (verdict.todo, verdict.kind, verdict.reason) == (False, None, "graded")


def test_empty_homework_with_open_dropbox_is_todo():
    task = {"id": "2", "status": "not-submitted", "grade_score": "11 / 23 pts"}
    verdict = classify_task_todo(task, evidence=OPEN)
    assert (verdict.todo, verdict.kind, verdict.reason) == (
        True,
        KIND_DROPBOX,
        "empty_homework_dropbox_open",
    )
    assert verdict.needs_evidence is False


def test_empty_homework_with_closed_dropbox_is_paper_and_done():
    task = {"id": "3", "status": "not-submitted", "grade_score": "4 / 9 pts"}
    verdict = classify_task_todo(task, evidence=CLOSED)
    assert (verdict.todo, verdict.reason) == (False, "empty_homework_paper")


def test_score_below_floor_is_a_real_low_score():
    # 40 / 100 was genuinely marked, not an empty homework: pin it to resubmit.
    task = {"id": "4", "status": "not-submitted", "grade_score": "40 / 100 pts"}
    verdict = classify_task_todo(task, evidence=OPEN)
    assert (verdict.todo, verdict.reason) == (False, "low_score")


def test_submitted_is_never_todo():
    by_badge = {"id": "5", "status": "submitted"}
    by_files = {"id": "6", "status": "not-submitted", "grade_score": ""}
    assert classify_task_todo(by_badge, evidence=CLOSED).reason == "submitted"
    verdict = classify_task_todo(by_files, evidence={**OPEN, "files": 1})
    assert (verdict.todo, verdict.reason) == (False, "submitted")


def test_not_assessed_follows_the_dropbox():
    open_task = {"id": "7", "status": "not-submitted", "has_submit_button": True}
    paper_task = {"id": "8", "status": "", "has_submit_button": False}
    assert classify_task_todo(open_task, evidence=OPEN).kind == KIND_DROPBOX
    paper = classify_task_todo(paper_task, evidence=CLOSED)
    assert (paper.todo, paper.kind, paper.reason) == (
        True,
        KIND_PAPER,
        "not_assessed_paper",
    )


def test_missing_evidence_is_listed_but_flagged():
    task = {"id": "9", "status": "not-submitted"}
    verdict = classify_task_todo(task, evidence={})
    assert (verdict.todo, verdict.kind) == (True, KIND_UNKNOWN)
    assert verdict.needs_evidence is True


def test_local_overrides_win_over_everything():
    scored = {"id": "10", "status": "submitted", "grade_score": "100 / 100 pts"}
    assert classify_task_todo(scored, pins={"10"}, evidence=OPEN).reason == "pinned"
    unsubmitted = {"id": "11", "status": "not-submitted", "has_submit_button": True}
    assert (
        classify_task_todo(unsubmitted, done={"11"}, evidence=OPEN).reason
        == "local_done"
    )


def test_evidence_defaults_to_what_the_task_carries():
    task = {"id": "12", "status": "not-submitted", "todo_evidence": OPEN}
    assert classify_task_todo(task).kind == KIND_DROPBOX
    # A hint page carries none of the evidence fields.
    assert task_evidence({"detail": {"description": "x"}}) is None
    assert task_evidence({"detail": {"dropbox_open": True, "files": 0}})["files"] == 0


# -- evidence -----------------------------------------------------------


def test_evidence_freshness():
    assert evidence_is_fresh(OPEN) is True
    assert evidence_is_fresh(None) is False
    assert evidence_is_fresh({"dropbox_open": True}) is False
    stale = dict(OPEN, checked_at=(datetime.now() - timedelta(days=3)).isoformat())
    assert evidence_is_fresh(stale) is False
    assert evidence_is_fresh(stale, ttl=10 * 24 * 3600) is True
    assert evidence_is_fresh({"dropbox_open": True, "checked_at": "not-a-date"}) is False


def test_dropbox_evidence_parsed_from_a_detail_page():
    from bs4 import BeautifulSoup

    html = """
    <main>
      <header class="f-title"><div class="f-title__body"><h3>Dropbox</h3></div></header>
      <table><tbody>
        <tr id="asset_82189817" class="file"><td><a href="/uploads/asset/file/82189817/">hw.pdf</a></td></tr>
        <tr id="asset_82189818" class="file"><td><a href="/uploads/asset/file/82189818/">hw2.pdf</a></td></tr>
      </tbody></table>
      <a class="btn" href="/student/classes/1/core_tasks/2/dropbox">Upload Submission</a>
      <p class="text-danger">This deadline has passed, any new files uploaded will be marked as late.</p>
      <div class="attachments"><a href="/attachments/YWJj">teacher.pdf</a></div>
    </main>
    """
    evidence = _dropbox_evidence(BeautifulSoup(html, "html.parser"))
    assert evidence == {"files": 2, "dropbox_open": True, "late_allowed": True}

    closed = """
    <main><header><h3>Task Details</h3></header>
      <a href="/attachments/YWJj">teacher.pdf</a>
    </main>
    """
    assert _dropbox_evidence(BeautifulSoup(closed, "html.parser")) == {
        "files": 0,
        "dropbox_open": False,
        "late_allowed": False,
    }


def test_evidence_from_detail_ignores_hint_pages():
    assert evidence_from_detail(None) is None
    assert evidence_from_detail({"description": "no dropbox fields"}) is None
    parsed = evidence_from_detail(
        {"files": 1, "dropbox_open": True, "late_allowed": False, "checked_at": "x"}
    )
    assert parsed["files"] == 1 and parsed["dropbox_open"] is True


# -- local state --------------------------------------------------------


def test_todo_state_roundtrip_and_tolerance(tmp_path: Path):
    path = tmp_path / "todo_state.json"
    assert load_todo_state(path) == {"version": 1, PIN_BUCKET: {}, DONE_BUCKET: {}}

    state = load_todo_state(path)
    assert set_override(state, PIN_BUCKET, "123", True) is True
    assert set_override(state, PIN_BUCKET, "123", True) is False
    # One task cannot be pinned and done at once: whichever is set last clears
    # the other, so the file never holds a contradiction only the ladder resolves.
    assert set_override(state, DONE_BUCKET, "123", True) is True
    assert "123" in state[DONE_BUCKET] and "123" not in state[PIN_BUCKET]
    assert set_override(state, PIN_BUCKET, "123", True) is True
    assert "123" in state[PIN_BUCKET] and "123" not in state[DONE_BUCKET]
    assert set_override(state, PIN_BUCKET, "123", False) is True
    assert set_override(state, PIN_BUCKET, "123", False) is False

    set_override(state, DONE_BUCKET, "456", True)
    save_todo_state(path, state)
    assert load_todo_state(path)[DONE_BUCKET].keys() == {"456"}

    path.write_text("{not json")
    assert load_todo_state(path)[PIN_BUCKET] == {}
    path.write_text(json.dumps({"pins": ["1", "2"], "done": {}}))
    assert set(load_todo_state(path)[PIN_BUCKET]) == {"1", "2"}


def test_config_roundtrip_empty_homework_pct(tmp_path: Path):
    cfg = tmp_path / "config.json"
    sess = tmp_path / "session.json"
    state = AppState(
        config_path=cfg,
        session_path=sess,
        active_profile="default",
        profile=ProfileConfig(name="default", empty_homework_pct=40.0),
        session=SessionConfig(name="default"),
    )
    save_profile(state)
    assert load_state(config_path=cfg, session_path=sess).profile.empty_homework_pct == 40.0
    assert todo_state_path(state) == cfg.parent / "todo_state.json"

    # The default is not written out, and anything unusable falls back to it.
    state.profile.empty_homework_pct = DEFAULT_EMPTY_HOMEWORK_PCT
    save_profile(state)
    assert "empty_homework_pct" not in json.loads(cfg.read_text())["defaults"]
    cfg.write_text('{"version": 1, "defaults": {"empty_homework_pct": true}}')
    assert (
        load_state(config_path=cfg, session_path=sess).profile.empty_homework_pct
        == DEFAULT_EMPTY_HOMEWORK_PCT
    )
    cfg.write_text('{"version": 1, "defaults": {"empty_homework_pct": 150}}')
    assert (
        load_state(config_path=cfg, session_path=sess).profile.empty_homework_pct
        == DEFAULT_EMPTY_HOMEWORK_PCT
    )


# -- CLI ----------------------------------------------------------------


def _todo_args(tmp_path: Path, *argv: str):
    from tahuti.__main__ import build_parser

    return build_parser().parse_args(
        [
            "todo",
            *argv,
            "--config",
            str(tmp_path / "config.json"),
            "--session-file",
            str(tmp_path / "session.json"),
            "--format",
            "json",
        ]
    )


def test_todo_cli_writes_and_shows_overrides(tmp_path: Path, capsys):
    from tahuti.__main__ import cmd_todo

    assert cmd_todo(_todo_args(tmp_path, "pin", "123", "https://x/student/classes/1/core_tasks/456")) == 0
    state_file = tmp_path / "todo_state.json"
    written = json.loads(state_file.read_text())
    assert set(written[PIN_BUCKET]) == {"123", "456"}

    assert cmd_todo(_todo_args(tmp_path, "done", "789")) == 0
    assert "789" in json.loads(state_file.read_text())[DONE_BUCKET]

    assert cmd_todo(_todo_args(tmp_path, "unpin", "123")) == 0
    assert "123" not in json.loads(state_file.read_text())[PIN_BUCKET]

    capsys.readouterr()  # drop what the earlier calls printed
    assert cmd_todo(_todo_args(tmp_path, "show")) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["ok"] is True
    assert set(shown["data"][DONE_BUCKET]) == {"789"}


def test_todo_cli_rejects_a_bad_target_without_writing(tmp_path: Path, capsys):
    from tahuti.__main__ import cmd_todo

    assert cmd_todo(_todo_args(tmp_path, "pin", "123", "not-a-task")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert not (tmp_path / "todo_state.json").exists()


# -- evidence carry-over -------------------------------------------------


def _hw(**extra):
    task = {
        "id": "1",
        "title": "HW",
        "due_date": "2026-12-01",
        "link": "/student/classes/1/core_tasks/1",
        "status": "not-submitted",
        "grade_score": "11 / 23 pts",
    }
    task.update(extra)
    return task


def test_carry_copies_evidence_when_the_card_is_unchanged():
    from tahuti.todo import carry_todo_evidence

    new = _hw()
    assert carry_todo_evidence(_hw(todo_evidence=OPEN), new) is True
    assert new["todo_evidence"] == OPEN


def test_carry_drops_evidence_when_the_card_changed():
    from tahuti.todo import carry_todo_evidence

    for change in (
        {"grade_score": "20 / 23 pts"},
        {"status": "submitted"},
        {"labels": ["Summative"]},
    ):
        new = _hw(**change)
        assert carry_todo_evidence(_hw(todo_evidence=OPEN), new) is False
        assert "todo_evidence" not in new


def test_carry_never_overwrites_evidence_the_new_task_has():
    from tahuti.todo import carry_todo_evidence

    new = _hw(todo_evidence=CLOSED)
    assert carry_todo_evidence(_hw(todo_evidence=OPEN), new) is False
    assert new["todo_evidence"] == CLOSED


def _all_tasks(result):
    return [t for s in ("upcoming", "past", "overdue") for t in result.get(s, [])]


def test_fresh_crawl_merge_keeps_saved_evidence():
    """A crawl rebuilds every task dict; the merge must keep todo_evidence.

    Without the carry-over the 24 h evidence TTL was in practice the
    snapshot's 15-minute TTL: every crawl dropped it and --todo re-fetched.
    """
    from tahuti.__main__ import merge_snapshot

    old = {"crawled_at": "2026-12-10T08:00:00", "past": [_hw(todo_evidence=OPEN)]}
    new = {"crawled_at": "2026-12-10T09:00:00", "past": [_hw()]}
    (task,) = _all_tasks(merge_snapshot(old, new))
    assert task["todo_evidence"] == OPEN

    changed = {"crawled_at": "2026-12-10T09:00:00", "past": [_hw(status="submitted")]}
    (task,) = _all_tasks(merge_snapshot(old, changed))
    assert "todo_evidence" not in task


def test_class_task_update_keeps_saved_evidence(tmp_path: Path):
    from tahuti.__main__ import load_snapshot, save_snapshot, update_snapshot_with_class_tasks

    path = tmp_path / "snapshot.json"
    save_snapshot(path, {"upcoming": [], "overdue": [], "past": [_hw(todo_evidence=OPEN)]})
    update_snapshot_with_class_tasks(path, [_hw()])
    (task,) = _all_tasks(load_snapshot(path))
    assert task["todo_evidence"] == OPEN


# -- the shared ladder ----------------------------------------------------


def test_apply_ladder_uses_fresh_evidence_without_fetching():
    from tahuti.todo import apply_todo_ladder

    calls = []
    result = {"past": [_hw(todo_evidence=OPEN)]}
    meta = apply_todo_ladder(result, fetch_detail=calls.append, want_todo=True)
    assert calls == []
    assert meta["evidence_fetched"] == 0
    assert [t["todo"]["reason"] for t in result["past"]] == ["empty_homework_dropbox_open"]


def test_apply_ladder_fetches_stale_evidence_and_writes_it_back():
    from tahuti.todo import apply_todo_ladder

    stale = dict(OPEN, checked_at=(datetime.now() - timedelta(days=2)).isoformat())
    detail = dict(CLOSED)
    result = {"past": [_hw(todo_evidence=stale)]}
    meta = apply_todo_ladder(result, fetch_detail=lambda link: detail, want_todo=False)
    assert meta["evidence_fetched"] == 1
    (task,) = result["past"]
    assert task["todo_evidence"]["dropbox_open"] is False
    assert task["todo"]["reason"] == "empty_homework_paper"


def test_apply_ladder_refresh_ignores_fresh_evidence():
    from tahuti.todo import apply_todo_ladder

    calls = []
    result = {"past": [_hw(todo_evidence=OPEN)]}

    def fetch(link):
        calls.append(link)
        return CLOSED

    apply_todo_ladder(result, fetch_detail=fetch, want_todo=False, refresh=True)
    assert calls == ["/student/classes/1/core_tasks/1"]
