"""Todo classification: card signals + dropbox evidence + local overrides.

``tahuti list --todo`` used to answer "is this task still work for me?" from the
task card alone, and the card cannot answer it.  A task that is already
submitted *and* scored is never todo under that rule, which is exactly the case
where a late resubmission is wanted; and a task the teacher scored 50% for an
empty dropbox looks graded.  Three layers of evidence replace it:

1. **Card signals** (free, already in the snapshot).  The submission badge is
   equivalent to "the dropbox holds files" (verified on 189/189 live tasks:
   every submitted card had files, every other card had none), and the grade
   string carries the score.
2. **Dropbox evidence** (one cached detail-page request per candidate).  Whether
   an upload control is still offered, whether the deadline banner allows a late
   upload, and how many student files are already there.
3. **Local overrides** (todo_state.json, beside the config file).  ``pins`` force
   a task into todo, which is the only way to say "I want to resubmit this
   anyway"; ``done`` forces it out, which is how paper homework handed in by hand
   is absorbed instead of being guessed at.

The school scores an *empty* homework at 50% of the maximum, rounded **down**:
11 / 23 and 4 / 9 are both floor(50%), not a rounded 50%.  A task carrying
exactly that score has not necessarily been handed in, so it is not treated as
graded: it falls through to the dropbox evidence and is todo while the dropbox
is still open.  The threshold is ``EMPTY_HOMEWORK_PCT`` and is configurable
through ``defaults.empty_homework_pct``.

Classification ladder, first match wins:

===== ======================================== ==========================
step  condition                                verdict
===== ======================================== ==========================
1     id in pins                               todo, reason ``pinned``
2     id in done                               not todo, ``local_done``
3     submitted / files in the dropbox         not todo, ``submitted``
4a    score > floor(pct x max)                 not todo, ``graded``
4b    score == floor(pct x max)                dropbox decides
4c    score < floor(pct x max)                 not todo, ``low_score``
5     grade status is not assessed             dropbox decides
6     not applicable, or anything else         not todo
===== ======================================== ==========================

"Dropbox decides" reads evidence that is fresh within
``TODO_EVIDENCE_TTL_SECONDS``: open -> todo (kind ``dropbox``); closed -> todo
only when nothing was ever scored (kind ``paper``, the absorbed paper homework),
and not todo when the empty-homework score was already given; missing -> todo
with kind ``unknown`` and ``needs_evidence=True``, so the caller fetches the
detail page instead of guessing.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import DEFAULT_EMPTY_HOMEWORK_PCT, _write_json
from .task_status import GradeStatus, get_grade_status, is_task_submitted

#: Percentage of the maximum score the school awards for an empty homework.
#: Overridable per profile through ``defaults.empty_homework_pct`` — the value
#: lives in :mod:tahuti.config so the profile loader can default it without
#: importing this module, which imports config for the state-file writer.
EMPTY_HOMEWORK_PCT = DEFAULT_EMPTY_HOMEWORK_PCT

#: How long dropbox evidence stays usable.  Longer than the HTTP response-cache
#: TTL on purpose: the response cache makes a *refetch* cheap, this makes it
#: rare.  A teacher closing a dropbox is not something that has to be noticed
#: within minutes, and ``--refresh`` re-reads everything anyway.
TODO_EVIDENCE_TTL_SECONDS = 24 * 3600

# The three shapes a todo can take.  ``kind`` is what a notification policy keys
# off: only ``dropbox`` is worth an alert.
KIND_DROPBOX = "dropbox"
KIND_PAPER = "paper"
KIND_UNKNOWN = "unknown"

# grade_score is rendered as "11 / 23 pts".  The fraction is what the
# empty-homework signature needs; a percentage cannot express floor(50%)
# (11 / 23 is 47.8%).
_FRACTION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")

_EPS = 1e-9


@dataclass(frozen=True)
class TodoVerdict:
    """One task's todo answer, with the reason it was reached."""

    todo: bool
    kind: str | None
    reason: str
    note: str
    needs_evidence: bool = False

    def as_dict(self) -> dict[str, Any]:
        """The JSON shape attached to a task by ``list --todo``."""
        return {
            "todo": self.todo,
            "kind": self.kind,
            "reason": self.reason,
            "note": self.note,
        }


# -- Score arithmetic ---------------------------------------------------


def parse_score_fraction(task: dict[str, Any]) -> tuple[float, float] | None:
    """Return (score, max_points) for *task*, or None if it has none.

    Reads the same fields as :func:tahuti.task_status.extract_score_percentage
    and keeps the fraction rather than the percentage: the empty-homework
    signature compares against floor(pct x max), which a percentage cannot
    reproduce.
    """
    detail = task.get("detail") or task.get("enriched_task") or {}
    raw = str(task.get("grade_score") or detail.get("grade_score") or "").strip()
    if not raw or raw == "-":
        return None
    m = _FRACTION_RE.search(raw)
    if not m:
        return None
    score, maximum = float(m.group(1)), float(m.group(2))
    if maximum <= 0:
        return None
    return score, maximum


def empty_homework_floor(max_points: float, pct: float = EMPTY_HOMEWORK_PCT) -> float:
    """The score the school gives an empty homework out of *max_points*.

    Rounded **down**, which is what makes 11 / 23 and 4 / 9 empty homeworks
    rather than near-misses.  The epsilon keeps a binary-float product like
    0.1 x 30 from flooring to the wrong integer.
    """
    return math.floor(max_points * (pct / 100.0) + _EPS)


def is_empty_homework_score(task: dict[str, Any], pct: float = EMPTY_HOMEWORK_PCT) -> bool:
    """True when *task*'s score is exactly the empty-homework signature."""
    fraction = parse_score_fraction(task)
    if fraction is None:
        return False
    score, maximum = fraction
    return abs(score - empty_homework_floor(maximum, pct)) <= _EPS


# -- Dropbox evidence ---------------------------------------------------


def evidence_from_detail(detail: Any) -> dict[str, Any] | None:
    """Extract dropbox evidence from a parsed detail page, or None.

    A hint page (what ``--details`` used to fetch) carries none of these fields,
    so it yields None and the caller fetches the real page instead of reading an
    absence as "no dropbox".
    """
    if not isinstance(detail, dict):
        return None
    if "dropbox_open" not in detail and "files" not in detail:
        return None
    return {
        "files": detail.get("files"),
        "dropbox_open": detail.get("dropbox_open"),
        "late_allowed": detail.get("late_allowed"),
        "checked_at": detail.get("checked_at"),
    }


def task_evidence(task: dict[str, Any]) -> dict[str, Any] | None:
    """The evidence *task* already carries, or None."""
    stored = task.get("todo_evidence")
    if isinstance(stored, dict) and ("dropbox_open" in stored or "files" in stored):
        return stored
    return evidence_from_detail(task.get("detail"))


def evidence_is_fresh(
    evidence: dict[str, Any] | None,
    *,
    ttl: int = TODO_EVIDENCE_TTL_SECONDS,
    now: datetime | None = None,
) -> bool:
    """True when *evidence* exists and was checked within *ttl* seconds."""
    if not isinstance(evidence, dict):
        return False
    checked_at = evidence.get("checked_at")
    if not checked_at:
        return False
    try:
        stamp = datetime.fromisoformat(str(checked_at))
    except (TypeError, ValueError):
        return False
    reference = now or datetime.now()
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone().replace(tzinfo=None)
    return (reference - stamp).total_seconds() < ttl


# -- The ladder ---------------------------------------------------------


def _dropbox_verdict(
    evidence: dict[str, Any] | None, *, empty_homework: bool
) -> TodoVerdict:
    """Step 4b / 5: let the dropbox decide.

    *empty_homework* distinguishes the two callers: a task that already carries
    the empty-homework score and whose dropbox is closed was graded as paper
    work and is done; a task nothing was ever scored for is todo either way --
    online (``dropbox``) or on paper (``paper``).
    """
    if not isinstance(evidence, dict) or evidence.get("dropbox_open") is None:
        return TodoVerdict(
            True,
            KIND_UNKNOWN,
            "missing_evidence",
            "Not submitted and not graded, but the dropbox state is unknown.",
            needs_evidence=True,
        )

    if evidence.get("dropbox_open"):
        return TodoVerdict(
            True,
            KIND_DROPBOX,
            "empty_homework_dropbox_open" if empty_homework else "not_assessed_dropbox_open",
            "Scored as an empty homework and the dropbox is still open -- resubmit."
            if empty_homework
            else "Not submitted and not graded; the dropbox is open.",
        )

    if empty_homework:
        return TodoVerdict(
            False,
            None,
            "empty_homework_paper",
            "Scored as an empty homework and the dropbox is closed -- graded as paper work.",
        )
    return TodoVerdict(
        True,
        KIND_PAPER,
        "not_assessed_paper",
        "Not submitted and not graded, and there is no dropbox -- paper homework.",
    )


def classify_task_todo(
    task: dict[str, Any],
    *,
    pins: Iterable[str] = (),
    done: Iterable[str] = (),
    empty_pct: float = EMPTY_HOMEWORK_PCT,
    evidence: dict[str, Any] | None = None,
) -> TodoVerdict:
    """Classify *task* along the ladder documented at module level.

    *evidence* defaults to whatever *task* already carries (see
    :func:task_evidence); pass it explicitly to classify against evidence the
    caller just fetched.  A verdict with ``needs_evidence`` set is not a final
    answer -- fetch the detail page and classify again.
    """
    task_id = str(task.get("id") or "")
    if task_id and task_id in pins:
        return TodoVerdict(
            True, KIND_DROPBOX, "pinned", "Pinned locally -- always shown as todo."
        )
    if task_id and task_id in done:
        return TodoVerdict(False, None, "local_done", "Marked done locally.")

    if evidence is None:
        evidence = task_evidence(task)

    files = evidence.get("files") if isinstance(evidence, dict) else None
    if (isinstance(files, int) and files > 0) or is_task_submitted(task):
        return TodoVerdict(False, None, "submitted", "Files are already in the dropbox.")

    fraction = parse_score_fraction(task)
    if fraction is not None:
        score, maximum = fraction
        floor = empty_homework_floor(maximum, empty_pct)
        if score > floor + _EPS:
            return TodoVerdict(False, None, "graded", "Graded with a real score.")
        if abs(score - floor) <= _EPS:
            return _dropbox_verdict(evidence, empty_homework=True)
        return TodoVerdict(
            False,
            None,
            "low_score",
            "Scored below the empty-homework floor -- pin it to keep it in todo.",
        )

    grade_status = get_grade_status(task)
    if grade_status is GradeStatus.NOT_ASSESSED:
        return _dropbox_verdict(evidence, empty_homework=False)
    if grade_status is GradeStatus.NOT_APPLICABLE:
        return TodoVerdict(False, None, "not_applicable", "Marked not applicable / exempt.")
    return TodoVerdict(
        False, None, "unclassified", "No submission or grading signal to act on."
    )


# -- Local overrides ----------------------------------------------------

#: The two buckets of :func:load_todo_state.
PIN_BUCKET = "pins"
DONE_BUCKET = "done"


def empty_todo_state() -> dict[str, Any]:
    """A fresh, empty local-override file."""
    return {"version": 1, PIN_BUCKET: {}, DONE_BUCKET: {}}


def _normalize_bucket(value: Any) -> dict[str, str]:
    """Coerce a bucket to {task_id: iso_timestamp}, dropping junk."""
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items() if str(k)}
    if isinstance(value, list):
        # A hand-written file may use a plain list of ids.
        return {str(v): "" for v in value if str(v)}
    return {}


def load_todo_state(path: str | Path) -> dict[str, Any]:
    """Read the local override file, tolerating a missing or broken one.

    Nothing here is a secret, but a corrupt file must not take ``list --todo``
    down with it: an unreadable override file reads as "no overrides", which is
    the safe direction (every task falls back to server evidence).
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return empty_todo_state()
    if not isinstance(data, dict):
        return empty_todo_state()
    state = empty_todo_state()
    state[PIN_BUCKET] = _normalize_bucket(data.get(PIN_BUCKET))
    state[DONE_BUCKET] = _normalize_bucket(data.get(DONE_BUCKET))
    return state


def save_todo_state(path: str | Path, state: dict[str, Any]) -> None:
    """Persist the local override file (0600, atomic, same writer as config)."""
    _write_json(Path(path), state)


def set_override(state: dict[str, Any], bucket: str, task_id: str, on: bool) -> bool:
    """Add or remove *task_id* in *bucket*; return whether anything changed.

    A task cannot be pinned and done at once -- pinning wins in the ladder, so
    setting one clears the other rather than leaving a contradiction in the file
    that only one code path would ever resolve.
    """
    other = DONE_BUCKET if bucket == PIN_BUCKET else PIN_BUCKET
    changed = False
    if on:
        if task_id not in state[bucket]:
            state[bucket][task_id] = datetime.now().isoformat(timespec="seconds")
            changed = True
        if state[other].pop(task_id, None) is not None:
            changed = True
    elif state[bucket].pop(task_id, None) is not None:
        changed = True
    return changed


# -- Evidence carry-over ------------------------------------------------

# The card fields whose change means the dropbox may have changed too.  The
# snapshot merge already invalidates the cached detail pages on exactly these,
# so stale evidence must not outlive the pages it was read from.
_CARRY_GUARD_FIELDS = ("grade_letter", "grade_score", "status")


def carry_todo_evidence(old_task: dict[str, Any], new_task: dict[str, Any]) -> bool:
    """Copy *old_task*'s dropbox evidence onto a freshly crawled *new_task*.

    A crawl builds every task dict from scratch, so without this the evidence
    ``list --todo`` saved would be lost on every crawl, and its 24 h TTL would in
    practice be the snapshot's 15-minute one.  Nothing is carried when the card
    changed (grade, status or labels): that is the signal that the dropbox may
    have changed as well, and the evidence is fetched again.  Returns whether
    anything was copied.
    """
    if "todo_evidence" in new_task:
        return False
    evidence = old_task.get("todo_evidence")
    if not isinstance(evidence, dict):
        return False
    if any(old_task.get(f) != new_task.get(f) for f in _CARRY_GUARD_FIELDS):
        return False
    if set(old_task.get("labels") or []) != set(new_task.get("labels") or []):
        return False
    new_task["todo_evidence"] = evidence
    return True


# -- Applying the ladder to a crawl result ------------------------------


def apply_todo_ladder(
    result: dict[str, Any],
    *,
    fetch_detail: Callable[[str], Any],
    want_todo: bool,
    pins: Iterable[str] = (),
    done: Iterable[str] = (),
    empty_pct: float = EMPTY_HOMEWORK_PCT,
    refresh: bool = False,
) -> dict[str, Any]:
    """Classify every task in *result* and keep the todo or the done side.

    This is the one implementation behind ``tahuti list --todo/--completed``
    and the MCP ``list_tasks(completed=...)`` filter, so the two cannot answer
    differently for the same task.

    *fetch_detail* takes a task link and returns a parsed detail page.  It is
    called only for tasks the ladder cannot decide without evidence, and only
    when the evidence the task carries is missing or stale (always, with
    *refresh*).  Fresh evidence is written onto the task as ``todo_evidence``;
    persisting it is the caller's job.  Each task gets its verdict under
    ``"todo"``, and *result*'s sections are filtered in place.

    Returns the meta block (``pins``, ``done``, ``evidence_fetched``,
    ``kinds``).
    """
    pins = set(pins)
    done = set(done)
    fetched = 0
    kinds: dict[str, int] = {}

    for section in ("upcoming", "past", "overdue"):
        if section not in result:
            continue
        kept = []
        for task in result.get(section) or []:
            evidence = task_evidence(task)
            usable = evidence if (evidence_is_fresh(evidence) and not refresh) else {}
            verdict = classify_task_todo(
                task, pins=pins, done=done, empty_pct=empty_pct, evidence=usable
            )
            if verdict.needs_evidence and task.get("link"):
                fetched += 1
                fresh = evidence_from_detail(fetch_detail(task["link"]))
                if fresh:
                    task["todo_evidence"] = fresh
                    verdict = classify_task_todo(
                        task, pins=pins, done=done, empty_pct=empty_pct, evidence=fresh
                    )
            task["todo"] = verdict.as_dict()
            if verdict.todo == want_todo:
                kept.append(task)
                if verdict.kind:
                    kinds[verdict.kind] = kinds.get(verdict.kind, 0) + 1
        result[section] = kept

    return {
        "pins": len(pins),
        "done": len(done),
        "evidence_fetched": fetched,
        "kinds": kinds,
    }
