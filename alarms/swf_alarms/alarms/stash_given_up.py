"""Alarm: stash_given_up.

The stash drain (swf-monitor scripts/stash-drain.py; swf-epicprod
docs/RUCIO_FAILOVER_STASH.md) registers in JLab Rucio the production
outputs that wait at BNL-XRD for their catalog row. A file that will not
register is tried again each hour up to the drain's attempt ceiling; past
it the drain gives up, and only a person brings the file home
(``stash-drain.py --entry <logical name>``). This alarm fires while the
drain's record lists such a file, one event per dataset, and clears when
every file of the dataset is home.

A storage or catalog probe that gives no answer uses up no attempt. On
2026-12-05 BNL-XRD's checksum queries failed for a day, the drain used up
all eight attempts of 2,979 outputs that were safe at the door, and
nothing reported it until the live watch found them on 2026-12-07.
"""
from __future__ import annotations

from collections import defaultdict

from ..common import Detection
from ..fetch import FetchError

PARAMS = {
    # Names listed in an event's detail, per dataset.
    "sample_names": 5,
}

QUERY = "SELECT value FROM swf_cached_product WHERE key = 'stash_state'"


def detect(client, params):
    sample = int(params.get("sample_names", 5))
    with client.db_conn.cursor() as cur:
        cur.execute(QUERY)
        row = cur.fetchone()
    value = (row or {}).get("value") or {}
    # No record, or one written before the drain listed its give-ups:
    # nothing is known. A failed read keeps the open events; a detection
    # that returned nothing would clear them.
    if "given_up" not in value:
        raise FetchError("the stash drain's record (swf_cached_product "
                         "stash_state) is missing or lists no give-ups")
    by_dataset = defaultdict(list)
    for entry in value.get("given_up") or []:
        owes = entry.get("owes") or entry.get("stashed_as") or ""
        by_dataset[owes.rsplit("/", 1)[0]].append(entry)
    ceiling = value.get("max_attempts")
    for dataset, entries in sorted(by_dataset.items()):
        last = max((e.get("last_attempt") or "") for e in entries)
        names = [(e.get("owes") or "").rsplit("/", 1)[-1] for e in entries[:sample]]
        yield Detection(
            dedupe_key=f"stash_given_up:{dataset}",
            subject=(f"stash drain gave up on {len(entries)} output"
                     f"{'s' if len(entries) != 1 else ''} of {dataset}"),
            body_context=(
                f"{len(entries)} production output(s) of {dataset} are at "
                f"BNL-XRD without a JLab Rucio row, and the stash drain has "
                f"stopped trying them after {ceiling} attempts. Last attempt "
                f"{last}; last reason: {entries[-1].get('reason', '')}. "
                f"Bring each home with scripts/stash-drain.py --entry "
                f"<logical name> once the cause is cleared; the pending "
                f"view is /pcs/stash/."),
            extra_data={"dataset": dataset, "count": len(entries),
                        "max_attempts": ceiling, "last_attempt": last,
                        "names": names},
        )
