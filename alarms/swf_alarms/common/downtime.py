"""Whether a queue is in a declared downtime, for alarms that leave one out."""
from __future__ import annotations


def in_downtime(conn, queue):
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
