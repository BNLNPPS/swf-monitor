"""Alarm: pilot_supply.

Too few pilots that can start are waiting at a queue whose jobs are waiting
for them. Harvester keeps 600 pilots waiting at the OSG pool, or as many as
there are activated jobs when those are fewer, so the next free slot always
finds one. The alarm is raised when, for ten minutes or longer, fewer than
half of those due can start. The monitor makes the judgment
(monitor_app/pilot_supply.py), the same one the room's pilot supply line
shows.

On 2026-12-26 the OSG submit host was paused for nine hours. Harvester then
counted 932 ended pilots as waiting and submitted one in almost two hours,
with 65 to 78 pilots waiting for thousands of jobs, and no alarm was raised.

When the submit host stops counting its pilots while jobs wait, the alarm is
raised too, or stays up: a missing count is not a recovery. A queue in a
declared downtime is left out. One event per queue.
"""
from __future__ import annotations

from datetime import datetime

from ..common import Detection, et
from ..common.downtime import in_downtime

PARAMS = {
    # PanDA queues, comma separated, whose submit host reports the pilots
    # that can start.
    "queues": "BNL_OSG_PanDA_1",
    # Without a count, the alarm is raised from this many waiting jobs.
    "min_waiting_jobs": 100,
}


def _time(value):
    return et(datetime.fromisoformat(value)) if value else None


def detect(client, params):
    p = {**PARAMS, **(params or {})}
    watched = [q.strip() for q in str(p["queues"]).split(",") if q.strip()]
    data = client.pilot_supply()
    supply = {q["queue"]: q for q in data["queues"]}
    for queue in watched:
        q = supply.get(queue)
        if q is None:
            raise RuntimeError(f"{queue}: the submit host's report names no pilots that can start")
        unknown = q["unknown"] and q["activated"] >= int(p["min_waiting_jobs"])
        if not (q["short"] or unknown) or in_downtime(client.db_conn, queue):
            continue
        read_at = _time(q["read_at"])
        jobs = f"{q['activated']:,} jobs have waited {data['activated_minutes']} minutes or longer."
        if unknown:
            subject = f"{queue}: {q['unknown']}" + (f", last count {read_at}" if read_at else "")
            lines = [jobs, "The submit host has not reported how many pilots can start, so "
                           "whether pilots still reach the pool is not known."]
        else:
            subject = (f"{queue} short of pilots since {_time(q['since'])}: "
                       f"{q['startable']} can start, {q['due']} due")
            lines = [
                f"At {read_at} HTCondor held {q['startable']} waiting pilots that can start; "
                f"{q['due']} are due. {jobs}",
                f"Waiting in HTCondor, startable or not: {q['waiting']}. Running: {q['running']}.",
                "Startable means never started and cleared to start by the image allocator. "
                "Check on osgsub01 that Harvester is submitting (panda-submitter.log), that the "
                "image allocator is running, and whether one site is ending the pilots at their "
                "start.",
            ]
        yield Detection(
            dedupe_key=f"pilot_supply:{queue}",
            subject=subject,
            body_context="\n".join(lines),
            extra_data={"queue": queue, "startable": q["startable"], "due": q["due"],
                        "activated": q["activated"], "since": q["since"],
                        "read_at": q["read_at"], "unknown": q["unknown"]},
        )
