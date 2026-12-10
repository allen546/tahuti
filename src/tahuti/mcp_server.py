"""MCP server for ManageBac — stdio transport."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .auth import build_client, hub_client
from .client import parse_task_url, task_id_from_target
from .config import own_state_refusal, snapshot_path, todo_state_path
from .exceptions import CommandError
from .filters import (
    InvalidViewError,
    filter_result_by_status,
    filter_result_by_subject,
    normalize_view,
    result_views,
    summary_of,
)
from .notifications import MNNHubClient
from .todo import (
    DONE_BUCKET,
    PIN_BUCKET,
    apply_todo_ladder,
    carry_todo_evidence,
    load_todo_state,
)

log = logging.getLogger(__name__)

mcp = FastMCP(
    "tahuti",
    instructions=(
        "ManageBac MCP server. Provides tools to interact with ManageBac: "
        "list/view tasks, inspect enrolled classes and grade composition, "
        "submit files, view notifications, calendar events, and timetables."
    ),
)


# ── Error sanitisation ───────────────────────────────────────────────
# Tool results land in the assistant's context, which may be influenced by
# content scraped from ManageBac.  Raw exception text can therefore leak
# local paths, session cookies, or a remote endpoint's response body.
_SENSITIVE_KEY_RE = re.compile(
    r"(cookie|token|password|passwd|secret|authorization|bearer|session)",
    re.IGNORECASE,
)


def _sanitize_error(exc: Exception) -> str:
    """Return a short, redacted description of *exc* safe for tool output."""
    text = str(exc)
    # Drop obvious credential material and keep the message short.
    if _SENSITIVE_KEY_RE.search(text):
        text = "an authentication or credential error occurred"
    text = "".join(
        ch for ch in text if ch == "\t" or (0x20 <= ord(ch) != 0x7F)
    )
    return text[:200]


def _error_payload(exc: Exception) -> str:
    """Build the JSON error string returned by MCP tools."""
    return json.dumps({"error": _sanitize_error(exc)})


def _hub_for(client) -> MNNHubClient:
    """Build a hub client whose endpoint the scraped page cannot choose.

    ``data-mnn-hub-endpoint`` comes out of scraped ManageBac HTML, and the hub
    token is sent as ``Authorization: Bearer <jwt>``.  Routing the raw value
    into ``MNNHubClient`` therefore let a poisoned page (or a TLS-stripping
    MITM, which ``verify_tls=False`` makes possible) pick the host that
    receives the JWT — including a cleartext ``http://`` one.

    ``client._validated_hub_endpoint`` is the guard that already protects the
    CLI path; it accepts the scraped value only when it is https, carries no
    userinfo or port, and names a known Faria hub, falling back to the host
    this domain expects.  All three notification tools go through here.
    """
    hub_endpoint, token = client.get_notification_token()
    return hub_client(
        client._validated_hub_endpoint(hub_endpoint),
        token,
        verify=client.session.verify,
    )


# ── Input validation ───────────────────────────────────────────────────
# Tool arguments come from a model, not a human reading an error message, so a
# malformed value must produce a short, actionable error rather than a 404 from
# ManageBac or a confusing traceback.  Every validator returns the coerced
# value and raises :class:`InvalidToolInput` otherwise.


class InvalidToolInput(Exception):
    """Raised when an MCP tool argument fails validation."""


# ManageBac object ids are plain integers.
_ID_RE = re.compile(r"^\d+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _require_numeric_id(value: object, field: str, example: str) -> str:
    """Return *value* as a bare numeric id string, or raise."""
    text = str(value or "").strip()
    if not _ID_RE.match(text):
        raise InvalidToolInput(
            f"{field} must be a numeric ManageBac id (e.g. {example!r}), got {text[:60]!r}"
        )
    return text


def _require_iso_date(value: object, field: str) -> str:
    """Return *value* as a valid ``YYYY-MM-DD`` date string, or raise."""
    text = str(value or "").strip()
    if not _ISO_DATE_RE.match(text):
        raise InvalidToolInput(
            f"{field} must be a YYYY-MM-DD date, got {text[:60]!r}"
        )
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise InvalidToolInput(f"{field} is not a real calendar date: {text!r}") from exc
    return text


def _require_readable_file(value: object, field: str = "file_path") -> str:
    """Return the absolute path of an existing regular file, or raise.

    Symlinks are followed so the check applies to whatever would actually be
    uploaded, but nothing outside an existing regular file is accepted: this
    keeps a confused tool call from pointing at ``/dev/…``, a directory, or a
    FIFO.
    """
    text = str(value or "").strip()
    if not text:
        raise InvalidToolInput(f"{field} is required and must be a local file path")
    if "\x00" in text:
        raise InvalidToolInput(f"{field} contains a NUL byte")
    try:
        path = Path(text).expanduser()
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise InvalidToolInput(f"{field} is not a usable path: {text[:60]!r}") from exc

    # Containment runs on the *resolved* path, so a symlink into tahuti's own
    # state is refused by its target, and before the existence check below: a
    # path inside tahuti's own directories is a policy question, not a typo
    # worth reporting twice.
    refusal = own_state_refusal(resolved, field=field)
    if refusal:
        raise InvalidToolInput(refusal)

    if not resolved.exists():
        raise InvalidToolInput(f"{field} does not exist: {text[:120]!r}")
    if not resolved.is_file():
        raise InvalidToolInput(
            f"{field} is not a regular file: {text[:120]!r}"
        )
    if not os.access(resolved, os.R_OK):
        raise InvalidToolInput(f"{field} is not readable: {text[:120]!r}")
    return str(resolved)


def _invalid_input(exc: InvalidToolInput) -> str:
    """Return the JSON error payload for a failed argument check."""
    return json.dumps({"error": str(exc)})


def _resolve_task_id(target: str) -> str:
    """Extract the task id from a task id or a full ManageBac task URL.

    Two shapes are accepted, matching the documented contract: a bare numeric
    id, or a URL/path carrying ``/core_tasks/<id>``.  Anything else used to
    yield the *entire* input as the "id" (``"https://…".split("core_tasks/")[-1]``
    with no separator present), and ``parse_task_url``'s "last path segment"
    fallback would happily return a *class* id for a class URL.

    The rule itself now lives in :func:`client.task_id_from_target`, which the
    CLI's ``view`` command also calls — the two surfaces used to derive it
    independently and disagreed about what to accept.  This wrapper keeps the
    :class:`InvalidToolInput` contract every tool here reports through.
    """
    try:
        return task_id_from_target(target)
    except CommandError as exc:
        raise InvalidToolInput(exc.message) from exc


def _class_and_task(client, target: str, pages: int = 10) -> tuple[str, str]:
    """Resolve *target* to ``(class_id, task_id)`` through the CLI's one ladder.

    Three tools here — ``submit_file``, ``delete_submission`` and
    ``get_teacher_feedback`` — each carried their own copy of this ladder, and
    each was wrong in a different way.  Two of them still ended in
    ``get_tasks_by_view``, the "second, overlapping source of the same tasks"
    that ``list_tasks`` was moved off, so a class whose tasks only appear on its
    own core_tasks page resolved here but not in the CLI's ``list``.
    ``delete_submission`` had no final step at all, so it reported tasks
    unresolvable that the CLI submits to.  The CLI's ``_resolve_task_ids`` is
    the ladder that survived that cleanup — URL, then the local snapshot, then
    ``crawl_all``, then ``find_task_by_id`` — and it is the only one left.

    The page budget is the CLI's default rather than the ad-hoc 3, 5 and 10 the
    three copies used, so the MCP tools now see exactly the task set the CLI
    does.  ``CommandError`` is that ladder's refusal; it is restated as an
    :class:`InvalidToolInput` so the ``{"error": ...}`` payload these tools
    already return on failure is still what a caller sees, instead of an
    exception escaping into the MCP transport.
    """
    from .__main__ import _resolve_task_ids

    try:
        return _resolve_task_ids(client, target, pages)
    except CommandError as exc:
        raise InvalidToolInput(exc.message) from exc


# ── Tasks ───────────────────────────────────────────────────────────────


@mcp.tool()
def list_tasks(
    view: str = "all",
    subject: str | None = None,
    graded: bool | None = None,
    submitted: bool | None = None,
    grade: str | None = None,
    tag: str | None = None,
    completed: bool | None = None,
    details: bool = False,
    pages: int = 10,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """List ManageBac tasks (upcoming, past, overdue).

    Args:
        view: "all", "upcoming", "past", or "overdue"
        subject: Filter by subject/class name (case-insensitive substring)
        graded: Filter by graded status (True=graded only, False=not graded only)
        submitted: Filter by submission status (True=submitted only, False=not submitted only)
        grade: Filter by specific grade letter or GPA (e.g. 'B', 'B-', '4.0')
        tag: Filter by label/tag query (supports 'a,b' OR and 'a+b' AND forms)
        completed: Filter by the todo ladder, same as `tahuti list --todo/--completed` (True=completed only, False=todo only). Uses dropbox evidence and local pins/done; may fetch detail pages for undecided tasks
        details: Fetch task detail pages (slower, one request per task)
        pages: Max pages per view (default 10)
        school: School subdomain (e.g. "myschool")
        domain: Base domain ("managebac.com" or "managebac.cn")
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    # Validate before any network call: an unrecognised view used to match none
    # of the three section checks, so the tool answered with three empty lists
    # and total_count 0 — a valid-looking "you have no homework".
    try:
        canonical_view = normalize_view(view)
    except InvalidViewError as exc:
        return json.dumps({"error": exc.message})

    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )

    # One canonical view drives which sections are *reported*, so the MCP tool
    # and filters.result_views can no longer disagree about what a view means.
    #
    # The task source is `crawl_all`, the same one the CLI's `list` command uses:
    # classes discovered from the dashboard, then each class's core_tasks page.
    # The per-view `tasks_and_deadlines` crawl this replaces is a second,
    # overlapping source of the same tasks, so the two surfaces could report
    # different sets — and a class whose tasks only appear on its own
    # core_tasks page would be missing here entirely.
    #
    # `view` is therefore a display filter over the result, not a crawl
    # selector — exactly the CLI's `--view` contract. Asking for one view still
    # crawls all three, because `crawl_all` does and the CLI's does too.
    # `fetch_notifications=False`: `result_views` slices only the three task
    # sections and the payload below names its seven keys explicitly, so the
    # tool never reads `notifications`.  The MCP surface that does is the
    # separate `get_notifications` tool, which fetches the hub itself.
    result = client.crawl_all(
        max_pages=pages, fetch_details=details, fetch_notifications=False
    )
    views = result_views(result, canonical_view)

    # The filtering is the CLI's own, not a second copy of it. Six three-line
    # blocks used to reimplement `filter_result_by_status` here, and subject
    # reimplemented `matches_subject` with `str.lower()` where the shared helper
    # casefolds — so a subject that only casefold-matches ("fussball" against a
    # class named "Fußball") matched in `tahuti list` and missed here. Same
    # class of bug as the crawl-source note above, on the filtering half.
    #
    # `filter_result_by_status` takes exactly these five filters and applies
    # each only when its argument is not None, so `graded=None` is still "no
    # filter". It has no `subject` parameter, so subject stays the CLI's
    # separate call. `views` is a fresh dict and the payload below names its
    # keys explicitly, so neither helper's bookkeeping (`summary`,
    # `subject_filter`) can reach the tool's output.
    if subject:
        views = filter_result_by_subject(views, subject)

    views = filter_result_by_status(
        views,
        graded=graded,
        submitted=submitted,
        grade=grade,
        tag=tag,
    )

    # `completed` folds the CLI's `--completed`/`--todo` pair into one tri-state.
    # It runs the same todo ladder as `tahuti list --todo` (card + dropbox
    # evidence + local pins/done), not the card-only `is_task_completed`, which
    # cannot see an empty homework scored 50% or an open dropbox.
    todo_meta = None
    if completed is not None:
        todo_meta = _apply_todo_ladder(_state, client, views, want_todo=not completed)

    upcoming = views["upcoming"]
    past = views["past"]
    overdue = views["overdue"]

    result = {
        "student_name": client.student_name,
        "school": client.school,
        "base_url": client.base,
        "crawled_at": datetime.now().isoformat(),
        "upcoming": upcoming,
        "past": past,
        "overdue": overdue,
        "summary": summary_of({"upcoming": upcoming, "past": past, "overdue": overdue}),
    }
    if todo_meta is not None:
        result["todo"] = todo_meta

    return json.dumps(result, indent=2, ensure_ascii=False)


def _apply_todo_ladder(state, client, views: dict, *, want_todo: bool) -> dict:
    """Run :func:`tahuti.todo.apply_todo_ladder` over a fresh crawl.

    The CLI reads its tasks out of the snapshot, so they already carry the
    dropbox evidence an earlier run saved.  This tool crawls from scratch, so
    the evidence is first carried over from the snapshot (same rule as the
    snapshot merge), and any evidence fetched here is written back to it.
    Without both halves every MCP call would re-fetch every undecided task's
    detail page.
    """
    from .__main__ import load_snapshot, save_snapshot

    snap_path = _snapshot_path_for(state)
    snapshot = load_snapshot(snap_path)
    stored = {
        t.get("id"): t
        for section in ("upcoming", "past", "overdue")
        for t in snapshot.get(section, [])
        if t.get("id")
    }
    for section in ("upcoming", "past", "overdue"):
        for task in views.get(section) or []:
            old = stored.get(task.get("id"))
            if old is not None:
                carry_todo_evidence(old, task)

    todo_state = load_todo_state(todo_state_path(state))
    meta = apply_todo_ladder(
        views,
        fetch_detail=lambda link: client.get_task_detail(link, from_hint=False),
        want_todo=want_todo,
        pins=todo_state[PIN_BUCKET],
        done=todo_state[DONE_BUCKET],
        empty_pct=state.profile.empty_homework_pct,
    )

    if meta["evidence_fetched"]:
        # Write back only onto tasks the snapshot already holds: inventing
        # snapshot entries here would bypass the merge's deletion bookkeeping.
        changed = False
        for section in ("upcoming", "past", "overdue"):
            for task in views.get(section) or []:
                old = stored.get(task.get("id"))
                evidence = task.get("todo_evidence")
                if old is not None and evidence and old.get("todo_evidence") != evidence:
                    old["todo_evidence"] = evidence
                    changed = True
        if changed:
            save_snapshot(snap_path, snapshot)

    return meta


def _snapshot_path_for(state) -> Path:
    """Return the snapshot file belonging to *state*'s config directory.

    The snapshot is written beside the config file, so this follows a
    non-default profile's location.  ``DEFAULT_SNAPSHOT_PATH`` only names the
    default one.

    Delegates to :func:`tahuti.config.snapshot_path` rather than restating the
    filename.  This used to spell ``"snapshot.json"`` out by hand while the
    CLI's ``_snapshot_path`` took it from the constant — which left the file
    read here and the file ``submit`` refuses to upload as own state as two
    independent decisions.  See that function's docstring for why they cannot
    be allowed to drift apart.
    """
    return snapshot_path(state)


@mcp.tool()
def view_task(
    task_id: str | None = None,
    task_url: str | None = None,
    pages: int = 10,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """View detailed information about a specific task.

    Provide either task_id or task_url. The task_url can be a full ManageBac URL.
    A bare task_id is looked up in the local snapshot and then, if needed, by
    crawling up to `pages` pages of the task lists — so passing the full URL is
    faster.

    Args:
        task_id: Numeric task ID (e.g. "1000026")
        task_url: Full task URL
        pages: Max pages to search when resolving by id
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    target = task_url or task_id
    if not target:
        return json.dumps({"error": "Provide task_id or task_url"})

    # Without this, a URL lacking "/core_tasks/" made the whole string the "id".
    try:
        resolved_id = _resolve_task_id(target)
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    from .__main__ import find_task_by_id, load_snapshot

    if "/core_tasks/" in target:
        # A task URL already names the detail page, so it is fetched as given;
        # the snapshot only supplies the metadata the listing carries.
        snapshot = load_snapshot(_snapshot_path_for(state))
        task = find_task_by_id(snapshot, resolved_id) or {
            "id": resolved_id,
            "link": target,
        }
        detail = client.get_task_detail(target)
    else:
        task = find_task_by_id(load_snapshot(_snapshot_path_for(state)), resolved_id)
        if not task:
            fallback = client.find_task_by_id(resolved_id, max_pages=pages)
            if isinstance(fallback, dict):
                task = fallback
        if not task:
            # A bare id names no URL, and get_task_detail would concatenate it
            # onto the base URL rather than fail cleanly.
            return json.dumps(
                {
                    "error": (
                        f"No task found for id {resolved_id} in the local snapshot "
                        f"or the first {pages} pages of the task lists; pass the "
                        "full task URL or raise pages"
                    )
                }
            )
        detail = (
            client.get_task_detail(task["link"], from_hint=False)
            if task.get("link")
            else {}
        )

    # get_task_detail reports a fetch failure by returning a truthy
    # {"error": ...} dict instead of raising, so without this the envelope below
    # would nest that error inside an otherwise-successful payload.
    if isinstance(detail, dict) and detail.get("error"):
        return json.dumps({"error": str(detail["error"])})

    return json.dumps({"task": task, "detail": detail}, indent=2, ensure_ascii=False)


@mcp.tool()
def resolve_attachment_url(
    attachment_url: str,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Turn a task attachment link into a directly downloadable URL.

    Attachment URLs from view_task / get_teacher_feedback
    (https://<school>.managebac.cn/attachments/...) need the user's login
    session, so curl/wget on them just gets redirected to the sign-in page.
    This tool uses the session to follow the link and returns the short-lived
    pre-signed storage URL it redirects to, which needs no cookie and can be
    downloaded with plain curl. Use it promptly: the signed URL expires.

    Returns {"resolved": true, "url": ...}. If "resolved" is false the server
    serves the file itself and cannot be downloaded without the session.

    Args:
        attachment_url: Full attachment URL as returned by view_task
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    try:
        result = client.resolve_attachment_url(attachment_url)
    except Exception as exc:  # noqa: BLE001 - tools report errors as JSON
        return _error_payload(exc)
    return json.dumps(result, indent=2, ensure_ascii=False)


# ── File submission ─────────────────────────────────────────────────────


@mcp.tool()
def submit_file(
    task_id: str,
    file_path: str,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Submit a file to a task's dropbox.

    The task_id can be a numeric ID or a full ManageBac URL.
    PREFER passing the full task URL (e.g. from the list_tasks results) to bypass resolution.

    Args:
        task_id: Task ID or full URL (e.g. "1000026" or "https://myschool.managebac.cn/student/classes/1000001/core_tasks/1000099")
        file_path: Local path to the file to upload (tahuti's own credential
            and cache files are refused)
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    # Ensure the upload path names an existing, readable regular file.
    try:
        safe_path = _require_readable_file(file_path)
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )

    # One ladder, the CLI's: a full task URL resolves from itself, and a bare id
    # is looked up in the local snapshot, then `crawl_all`, then
    # `find_task_by_id`.  The `get_tasks_by_view` steps this replaces came from
    # the second, overlapping task source `list_tasks` was moved off.
    try:
        class_id, resolved_id = _class_and_task(client, task_id)
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    try:
        result = client.submit_file(class_id, resolved_id, safe_path)
        # Eagerly refresh snapshot
        try:
            from .__main__ import (
                DEFAULT_SNAPSHOT_PATH,
                load_snapshot,
                find_task_by_id,
                update_snapshot_with_class_tasks,
            )
            snapshot = load_snapshot(DEFAULT_SNAPSHOT_PATH)
            existing = find_task_by_id(snapshot, resolved_id)
            class_name = existing.get("class_name") if existing else None
            fresh_tasks = client.get_class_tasks(
                class_id, class_name=class_name, bypass_cache=True
            )
            if fresh_tasks:
                update_snapshot_with_class_tasks(
                    DEFAULT_SNAPSHOT_PATH, fresh_tasks, client=client
                )
            elif existing:
                existing["status"] = "submitted"
                existing["has_submit_button"] = False
                update_snapshot_with_class_tasks(
                    DEFAULT_SNAPSHOT_PATH, [existing], client=client
                )
        except Exception:
            pass
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_payload(e)


@mcp.tool()
def delete_submission(
    task_id: str,
    asset_id: str,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Delete a submitted file from a task's dropbox on ManageBac.

    The task_id can be a numeric ID or a full ManageBac URL.
    The asset_id can be a numeric asset ID or the filename.

    Args:
        task_id: Task ID or full URL (e.g. "1000026" or "https://myschool.managebac.cn/student/classes/1000001/core_tasks/1000099")
        asset_id: The asset ID (e.g. "82189817") or filename of the submission to delete
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )

    # The same one ladder `submit_file` and the CLI use.  This tool's own copy
    # ended at `get_tasks_by_view`, with no `find_task_by_id` step, so it
    # answered "Could not resolve class_id" for tasks the CLI happily submits
    # to — the divergence this replaces.
    try:
        class_id, resolved_id = _class_and_task(client, task_id)
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    try:
        result = client.delete_submission(class_id, resolved_id, asset_id)
        try:
            from .__main__ import (
                DEFAULT_SNAPSHOT_PATH,
                load_snapshot,
                find_task_by_id,
                update_snapshot_with_class_tasks,
            )

            if result.get("remaining_submissions", 0) == 0:
                old_snapshot = load_snapshot(DEFAULT_SNAPSHOT_PATH)
                existing = find_task_by_id(old_snapshot, resolved_id)
                if existing:
                    existing["status"] = "not-submitted"
                    existing["has_submit_button"] = True
                    update_snapshot_with_class_tasks(
                        DEFAULT_SNAPSHOT_PATH, [existing], client=client
                    )
        except Exception:
            pass
        return json.dumps(result, indent=2)
    except Exception as e:
        return _error_payload(e)


@mcp.tool()
def get_teacher_feedback(
    task_id: str | None = None,
    task_url: str | None = None,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Fetch teacher feedback for all submitted files on a task's dropbox.

    Provide either task_id (numeric) or task_url (full ManageBac URL).
    Returns comment text, rubric scores, and any teacher-attached files for
    each submission.

    PREFER passing the full task URL (from list_tasks results) to avoid
    expensive task-list resolution.

    Args:
        task_id: Numeric task ID (e.g. "1000099")
        task_url: Full task URL (e.g. "https://myschool.managebac.cn/student/classes/1000001/core_tasks/1000099")
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    target = task_url or task_id
    if not target:
        return json.dumps({"error": "Provide task_id or task_url"})

    # This tool's copy was the only one with the right *shape* — snapshot, then
    # `crawl_all`, then `find_task_by_id` — but with its own page budgets (5 and
    # 10) and no validation of the target, so it accepted a URL the other tools
    # refuse.  The CLI's ladder is now the single copy all three share.
    try:
        class_id, resolved_id = _class_and_task(client, target)
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    result = client.get_teacher_feedback(class_id, resolved_id)
    return json.dumps(result, indent=2, ensure_ascii=False)



# ── Notifications ───────────────────────────────────────────────────────


@mcp.tool()
def get_notifications(
    page: int = 1,
    per_page: int = 20,
    unread_only: bool = False,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Fetch notifications from ManageBac.

    Args:
        page: Page number (default 1)
        per_page: Items per page (default 20)
        unread_only: Only show unread notifications
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    hub = _hub_for(client)

    stats = hub.stats()
    filter_ = "unread" if unread_only else "all"
    result = hub.list(page=page, per_page=per_page, filter_=filter_)
    return json.dumps(
        {"stats": stats, "items": result["items"], "meta": result["meta"]},
        indent=2,
        ensure_ascii=False,
    )


@mcp.tool()
def mark_notification(
    notification_id: int,
    action: str = "read",
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Mark a notification as read, unread, starred, or unstarred.

    Args:
        notification_id: Numeric notification ID
        action: "read", "unread", "star", or "unstar"
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    hub = _hub_for(client)

    actions = {
        "read": hub.mark_read,
        "unread": hub.mark_unread,
        "star": hub.star,
        "unstar": hub.unstar,
    }
    fn = actions.get(action)
    if not fn:
        return json.dumps(
            {"error": f"Unknown action: {action}. Use read/unread/star/unstar"}
        )

    ok = fn(notification_id)
    return json.dumps({"ok": ok, "notification_id": notification_id, "action": action})


@mcp.tool()
def mark_all_notifications_read(
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Mark all notifications as read.

    Args:
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    hub = _hub_for(client)
    ok = hub.mark_all_read()
    return json.dumps({"ok": ok, "action": "mark_all_read"})


# ── Calendar ────────────────────────────────────────────────────────────


@mcp.tool()
def get_calendar_events(
    start_date: str | None = None,
    end_date: str | None = None,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Fetch calendar events for a date range.

    Dates are YYYY-MM-DD strings. Defaults to today through +6 days.

    Args:
        start_date: Start date (YYYY-MM-DD)
        end_date: End date (YYYY-MM-DD)
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    # These land straight in ManageBac query params, so validate the shape
    # rather than letting the server 404 on whatever the model sent.
    try:
        start = _require_iso_date(start_date, "start_date") if start_date else date.today().isoformat()
        end = _require_iso_date(end_date, "end_date") if end_date else (date.today() + timedelta(days=6)).isoformat()
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    events = client.get_calendar_events(start, end)
    return json.dumps(
        {"start": start, "end": end, "events": events}, indent=2, ensure_ascii=False
    )


@mcp.tool()
def get_ical_feed(
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Fetch the raw iCal feed for the calendar.

    Returns the iCal text content. Parse with an iCal library to extract events.

    Args:
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    return client.get_ical_feed()


# ── Timetable ───────────────────────────────────────────────────────────


@mcp.tool()
def get_timetable(
    date_str: str | None = None,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Fetch the weekly timetable.

    Args:
        date_str: Start date of week (YYYY-MM-DD). Defaults to this week.
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    try:
        week_of = _require_iso_date(date_str, "date_str") if date_str else None
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    result = client.get_timetable(week_of)
    return json.dumps(result, indent=2, ensure_ascii=False)


# ── Grades ──────────────────────────────────────────────────────────────


@mcp.tool()
def list_classes(
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """List all classes for the current student with their IDs and current overall grades.

    Args:
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    try:
        classes_map = client.get_classes()
    except Exception as exc:
        return _error_payload(exc)

    classes = []
    for cid, cname in classes_map.items():
        entry = {"id": str(cid), "name": cname}
        try:
            grade_data = client.get_class_grades(cid, class_name=cname)
            if isinstance(grade_data, dict) and "overall" in grade_data:
                entry["overall"] = grade_data["overall"]
        except Exception:
            pass
        classes.append(entry)
    return json.dumps({"classes": classes}, indent=2, ensure_ascii=False)


@mcp.tool()
def get_class_grades(
    class_id: str,
    school: str | None = None,
    domain: str | None = None,
    cookie: str | None = None,
    profile: str | None = None,
    verify_tls: bool = True,
    retry: int = 3,
) -> str:
    """Get grade details, grade composition, and grading scale for a specific class.

    Args:
        class_id: Numeric class ID (e.g. "11516148")
        school: School subdomain
        domain: Base domain
        cookie: Session cookie override
        profile: Profile name
        verify_tls: Set to False to disable TLS certificate verification
        retry: Max retries with exponential backoff (default 3, 0=off)
    """
    try:
        cid = _require_numeric_id(class_id, "class_id", "11516148")
    except InvalidToolInput as exc:
        return _invalid_input(exc)

    _state, client, _email = build_client(
        school=school,
        domain=domain,
        cookie=cookie,
        profile=profile,
        verify=verify_tls,
        retry=retry,
    )
    try:
        classes_map = client.get_classes()
        class_name = classes_map.get(cid)
        grade_data = client.get_class_grades(cid, class_name=class_name)
    except Exception as exc:
        return _error_payload(exc)
    return json.dumps(grade_data, indent=2, ensure_ascii=False)


# ── Entry point ─────────────────────────────────────────────────────────


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
