"""Alarm: queue_stalled.

A production queue has jobs waiting in PanDA and none running, for one of
two reasons that call for a person:

- its pilots fail: every pilot that ended since the last one that worked
  failed or was cancelled, for ``failing_hours`` or longer. The site is not
  taking them, or they die at the start.
- its jobs have waited ``waiting_hours`` or longer with nothing running,
  whatever the pilots do.

Zero running alone is ordinary: a site's batch system can hold pilots for
many hours, and a canary waits alone between passes. In the two months to
2026-12-18 JLab stood at zero with jobs waiting for 7 to 27 hours several
times and recovered by itself, its pilots queued and none refused.

GREX's compute element refused every pilot from 2026-12-12 and JLab's from
2026-12-17, each with an expired host certificate. The queues read as idle
and no alarm was raised; the pilots' own records named the cause from the
first refusal.

A queue in a declared downtime is left out. One event per queue, cleared
when a job runs or nothing waits.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..common import Detection

PARAMS = {
    # PanDA queues, comma separated: the queues ePIC production runs on.
    "queues": ("BNL_OSG_PanDA_1, JLAB_PanDA_1, UM_GREX_PanDA_1, NERSC_Perlmutter_epic, "
               "NERSC_Perlmutter_epic_es, BNL_ePIC_GOOGLE, BNL_ePIC_GOOGLE_es"),
    # Pilots failing: this many in a row, the first of them this long ago.
    "min_failed_pilots": 5,
    "failing_hours": 2,
    # Jobs waiting: this many production jobs, each for this long.
    "min_waiting_jobs": 20,
    "waiting_hours": 24,
}

ET = ZoneInfo("America/New_York")


def _utc(value):
    if not value:
        return None
    at = datetime.fromisoformat(str(value))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _et(at):
    return at.astimezone(ET).strftime("%m/%d %H:%M ET")


def _in_downtime(conn, queue):
    """Whether the front's last decision on the queue read a declared
    downtime in force."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT extra_data->>'declared' AS declared FROM swf_applog "
            "WHERE app_name = 'epicprod' AND instance_name = 'front' "
            "AND extra_data->>'action' = 'front_decision' "
            "AND extra_data->>'subject_key' = %s "
            "AND timestamp > now() - interval '6 hours' "
            "ORDER BY timestamp DESC LIMIT 1", [queue])
        row = cur.fetchone()
    return bool(row) and row["declared"] == "in_force"


def detect(client, params):
    p = {**PARAMS, **(params or {})}
    watched = [q.strip() for q in str(p["queues"]).split(",") if q.strip()]
    waiting_hours = int(p["waiting_hours"])
    failing_for = timedelta(hours=float(p["failing_hours"]))
    supply = {q["queue"]: q for q in
              client.queue_supply(waiting_hours=waiting_hours).get("queues") or []}
    now = datetime.now(timezone.utc)
    for queue in watched:
        q = supply.get(queue)
        if not q or not q["waiting"] or q["running"]:
            continue
        pilots = q.get("pilots") or {}
        failed = int(pilots.get("failed") or 0)
        first = _utc(pilots.get("first_failed"))
        worked = _utc(pilots.get("last_worked"))
        failing = (not pilots.get("running") and failed >= int(p["min_failed_pilots"])
                   and first is not None and now - first >= failing_for)
        waited = q["waiting_long"] >= int(p["min_waiting_jobs"])
        if not (failing or waited) or _in_downtime(client.db_conn, queue):
            continue
        jobs = f"{q['waiting']:,} job{'' if q['waiting'] == 1 else 's'} waiting, none running"
        if failing:
            why = f"all {failed:,} pilots since {_et(first)} failed"
        else:
            why = f"{q['waiting_long']:,} of them for over {waiting_hours} h"
        message = " ".join(str(pilots.get("message") or "").split())
        lines = [
            f"Last pilot that worked: {_et(worked) if worked else 'none in 14 days'}.",
            f"Pilots since then: {failed:,} failed, {int(pilots.get('running') or 0):,} running, "
            f"{int(pilots.get('pending') or 0):,} queued at the site.",
        ]
        if failed and message:
            lines.append(f"The newest failure says: {message[:500]}")
        yield Detection(
            dedupe_key=f"queue_stalled:{queue}",
            subject=f"{queue} stalled: {jobs}; {why}",
            body_context="\n".join(lines),
            extra_data={"queue": queue, "waiting": q["waiting"],
                        "waiting_long": q["waiting_long"], "failed_pilots": failed,
                        "first_failed": first.isoformat() if first else None,
                        "last_worked": worked.isoformat() if worked else None,
                        "cause": "pilots_failing" if failing else "waiting"},
        )
