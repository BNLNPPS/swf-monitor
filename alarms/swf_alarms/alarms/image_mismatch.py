"""Alarm: image_mismatch.

Jobs wait at a queue whose nodes cannot take them: its pilots run in one
container image and are given only jobs that name that image. Harvester
counts the jobs as waiting all the same and keeps starting nodes, each of
which finds no work and ends after about 20 minutes.

On the night of 2026-11-16 one test job without an image kept Perlmutter
starting nodes for twelve hours: 156 nodes, 55 node-hours, and no alarm.

The monitor makes the judgment, by the rule that admits submissions to the
queue (/api/panda/image-mismatch/). One event per task and queue, cleared when
none of its jobs waits there.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..common import Detection, et

PARAMS = {
    # PanDA queues, comma separated, whose pilots serve one image and whose
    # nodes are charged for.
    "queues": "NERSC_Perlmutter_epic_es",
    # A job has waited this long.
    "waiting_minutes": 5,
}


def detect(client, params):
    p = {**PARAMS, **(params or {})}
    queues = [q.strip() for q in str(p["queues"]).split(",") if q.strip()]
    for task in client.image_mismatch(queues)["tasks"]:
        since = datetime.fromisoformat(task["since"])
        since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - since < timedelta(minutes=int(p["waiting_minutes"])):
            continue
        queue, owner = task["queue"], task["produsername"] or "owner not recorded"
        yield Detection(
            dedupe_key=f"image_mismatch:{queue}:{task['jeditaskid']}",
            subject=f"{queue}: no node can take task {task['jeditaskid']} ({owner})",
            body_context="\n".join([
                f"Jobs waiting since {et(since)}: {task['jobs']}, the first {task['pandaid']}.",
                f"Image asked for: {task['image'] or 'none'}. "
                f"Served there: {', '.join(task['served'])}.",
                "Harvester keeps starting nodes for them, and each ends without work. Cancel "
                "the task, or submit it again with the image served.",
            ]),
            extra_data={k: task[k] for k in ("queue", "jeditaskid", "pandaid", "produsername",
                                             "jobs", "image", "served", "since")},
        )
