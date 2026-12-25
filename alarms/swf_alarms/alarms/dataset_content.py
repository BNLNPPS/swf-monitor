"""Alarm: dataset_content.

The dataset check (swf-epicprod docs/EPICPROD_VALIDATION.md, Dataset check)
compares the output datasets of every ended production task with the jobs the
task was submitted to run, hourly. This alarm fires for each task whose
datasets miss a job's file, hold two files of one job, list an entry with no
file on any storage, or hold a file of no job, and clears when the check finds
the task sound. An Event Service task (``unit`` of its finding: ``event``) is
compared by events, so its missing and doubled are counts of events. It fires as well when the check itself has stopped: the
earlier content check ran on request only, and from 7 September to
24 December 2026 nothing ran it.
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..common import Detection, et

PARAMS = {
    # The check runs hourly: two missed runs.
    "max_age_hours": 3,
}

QUERY = "SELECT value FROM swf_cached_product WHERE key = 'dataset_check'"
WHAT = (("missing", "missing"), ("doubled", "doubled"),
        ("no_file", "listed without a file"), ("unexpected", "of no job"))
EVENT_WHAT = (("missing", "events missing"), ("doubled", "events doubled"),
              ("no_file", "files listed without a copy"),
              ("unexpected", "files of no job"))
REPAIR = ("A missing file is made by Rerun Residual on the task's page; a second "
          "file or an entry without a file is taken out of its dataset.")
EVENT_REPAIR = ("Missing events are made by a further run of the task; doubled "
                "events are taken out with swf-epicprod scripts/es-dedup.py.")


def detect(client, params):
    max_age = float(params.get("max_age_hours", 3))
    with client.db_conn.cursor() as cur:
        cur.execute(QUERY)
        row = cur.fetchone()
    value = (row or {}).get("value") or {}
    checked = value.get("checked_at")
    at = datetime.fromisoformat(checked) if checked else None
    if at is None or (datetime.now(timezone.utc) - at).total_seconds() > max_age * 3600:
        yield Detection(
            dedupe_key="dataset_content:stopped",
            subject=("the dataset check has never run" if at is None else
                     f"the dataset check has not run since {et(at)}"),
            body_context=(
                "The hourly check of ended tasks' output datasets is not "
                "running or not completing, so a missing or doubled file "
                "goes unreported. Check the epicprod action stream "
                "(action=dataset_check) and run it with "
                "scripts/enqueue-ops-message.py dataset_check."),
            extra_data={"max_age_hours": max_age, "checked_at": checked},
        )
    for name, f in sorted((value.get("tasks") or {}).items()):
        if f.get("sound"):
            continue
        by_event = f.get("unit") == "event"
        what = EVENT_WHAT if by_event else WHAT
        counts = {k: f.get(k) or 0 for k, _ in what}
        if f.get("error"):
            subject = f"output datasets of {name} could not be checked"
            detail = f.get("error")
        elif any(counts.values()):
            subject = (f"output of {name}: " + ", ".join(
                f"{counts[k]} {label}" for k, label in what if counts[k]))
            given = f", given {f.get('events')} events over its attempts," if by_event else ""
            detail = (f"The task ran {f.get('jobs')} jobs{given} and its datasets hold "
                      f"{f.get('files')} files. ") + " ".join(
                f"{label.capitalize()}: {', '.join(str(x) for x in f.get(k + '_sample') or [])}."
                for k, label in what if counts[k])
        else:
            continue
        yield Detection(
            dedupe_key=f"dataset_content:{name}",
            subject=subject,
            body_context=(
                f"{detail} PanDA task {f.get('jedi_task_id')}, ended "
                f"{et(datetime.fromisoformat(f['ended_at']))}; datasets: "
                f"{', '.join(f.get('datasets') or []) or 'not known'}. "
                f"{EVENT_REPAIR if by_event else REPAIR}"),
            extra_data={"task": name, "jedi_task_id": f.get("jedi_task_id"), **counts},
        )
