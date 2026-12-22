"""Alarm: tls_cert_expiry.

The PanDA and OSG service hosts and the BNL_PROD_DISK_1 storage doors
carry one-year InCommon IGTF host certificates that renew by hand. An
expired certificate reaches collaborators first, as a browser error on
every log link, and a certificate served without its intermediate fails
in any browser without the grid CA bundle. The doors are listed by node,
not by their round-robin name ``dcintdoor``, so that one node's expired
certificate is not hidden behind the other's; on 2026-11-16
dcint-door001 was found serving a certificate expired since 10/14,
refusing every pilot stage-out that reached it. The message broker on
pandaserver02 (port 61612) keeps a copy of the host certificate of its own;
that copy expired on 2026-12-21 while the web server beside it served a
renewed one. This alarm reads the certificate each
listed host serves and raises a ping when it is inside the warning
window, expired, unreadable, or served without its chain. The event
clears on the tick after the certificate is renewed.

The compute elements of the sites we submit pilots to are judged too. An
expired certificate there stops every pilot of the site: GREX's expired on
2026-12-13 and JLab's on 2026-12-17, unannounced. HTCondor carries its TLS
handshake inside its own messages and a site may admit only the submitting
host, so the harvester reporter on that host reads them hourly
(docs/HARVESTER_REPORTER.md) and this alarm judges its record.

Severity is ``ping``: a reminder that an action is due, not an outage.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

from ..common import ET, Detection

PARAMS = {
    # host or host:port, comma separated; port defaults to 443.
    "hosts": ("osgsub01.sdcc.bnl.gov, pandaharvester01.sdcc.bnl.gov, "
              "pandamon01.sdcc.bnl.gov, pandaserver02.sdcc.bnl.gov, "
              "pandaserver02.sdcc.bnl.gov:61612, "
              "pandaserver01.sdcc.bnl.gov:25443, "
              "dcint-door001.sdcc.bnl.gov, dcint-door002.sdcc.bnl.gov"),
    # Hosts judged on expiry alone: grid storage doors, whose clients
    # verify against the IGTF CA directory, which holds the intermediate
    # the doors do not send.
    "expiry_only_hosts": "dcint-door001.sdcc.bnl.gov, dcint-door002.sdcc.bnl.gov",
    # Compute elements (host:port) read by the harvester reporter, and the
    # host whose record carries them.
    "compute_elements": "osg-ce-2.jlab.org:9619, grex-osg-ce-01.hpc.umanitoba.ca:9619",
    "compute_element_reporter": "pandaharvester01",
    # A compute element with no good reading for this long is unreadable.
    "compute_element_stale_hours": 24,
    # Ping this many days before expiry.
    "warn_days": 7,
    # Per-host connect and handshake limit, seconds.
    "timeout_s": 8,
}

SEVERITY = "ping"


def _targets(raw):
    for item in str(raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        host, _, port = item.partition(":")
        yield host, int(port or 443)


def _served_chain(host, port, timeout):
    """The PEM certificates the server sends, leaf first, read through
    ``openssl s_client`` without verification: the point is to read
    what is served, expired or not, and how much of the chain comes
    with it."""
    out = subprocess.run(
        ["openssl", "s_client", "-connect", f"{host}:{port}",
         "-servername", host, "-showcerts"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    text = out.stdout.decode(errors="replace")
    blocks = []
    current = None
    for line in text.splitlines():
        if line.startswith("-----BEGIN CERTIFICATE-----"):
            current = [line]
        elif current is not None:
            current.append(line)
            if line.startswith("-----END CERTIFICATE-----"):
                blocks.append("\n".join(current) + "\n")
                current = None
    if not blocks:
        tail = (out.stderr.decode(errors="replace").strip().splitlines()
                or ["no certificate in the handshake"])[-1]
        raise RuntimeError(tail[:200])
    return blocks[0], blocks


def _cert_facts(pem, timeout):
    """Subject, issuer, and notAfter of one PEM certificate, read
    through the openssl command line: the engine venv carries no X.509
    parser and the host always has openssl."""
    out = subprocess.run(
        ["openssl", "x509", "-noout", "-subject", "-issuer", "-enddate",
         "-nameopt", "RFC2253"],
        input=pem.encode(), capture_output=True, timeout=timeout, check=True)
    facts = {}
    for line in out.stdout.decode(errors="replace").splitlines():
        key, _, value = line.partition("=")
        facts[key.strip()] = value.strip()
    not_after = datetime.strptime(facts["notAfter"], "%b %d %H:%M:%S %Y %Z")
    return {
        "subject": facts.get("subject", ""),
        "issuer": facts.get("issuer", ""),
        "not_after": not_after.replace(tzinfo=timezone.utc),
    }


def _cn(name):
    for part in name.split(","):
        if part.strip().startswith("CN="):
            return part.strip()[3:]
    return name


def _expiry_problem(not_after, now, warn_days):
    """What is wrong with the date, or None while it is far enough off."""
    days = (not_after - now).total_seconds() / 86400
    if days > warn_days:
        return None
    date = not_after.astimezone(ET).strftime("%Y-%m-%d")
    return f"{'expired' if days < 0 else 'expires'} {date}"


def _key(name, not_after, now):
    """An event keeps its first title, so an expiry reached while the warning
    stands is a new event: "expires" clears and "expired" is raised."""
    return f"cert:{name}" + (":expired" if not_after and not_after < now else "")


def _utc(stamp):
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _compute_elements(client, params, now, warn_days):
    """The site compute elements, from the harvester reporter's record. The
    last good reading stands while a read fails: the date it gave holds
    until the certificate is replaced."""
    p = {**PARAMS, **params}
    names = [t.strip() for t in str(p["compute_elements"] or "").split(",") if t.strip()]
    if not names:
        return
    reporter = p["compute_element_reporter"]
    # A failed database read raises: the engine keeps the open events.
    with client.db_conn.cursor() as cur:
        cur.execute("SELECT value FROM swf_cached_product WHERE key = %s",
                    [f"host_report:{reporter}"])
        row = cur.fetchone()
    record = (row or {}).get("value") or {}
    if isinstance(record, str):
        record = json.loads(record)
    readings = record.get("compute_elements") or {}
    stale = timedelta(hours=float(p["compute_element_stale_hours"]))
    for name in names:
        reading = readings.get(name) or {}
        host = name.partition(":")[0]
        not_after = _utc(reading["not_after"]) if reading.get("not_after") else None
        read_at = _utc(reading["read_at"]) if reading.get("read_at") else None
        problem = _expiry_problem(not_after, now, warn_days) if not_after else None
        if problem:
            body = (f"Host certificate of the compute element {name}, issued by "
                    f"{_cn(reading.get('issuer') or '')}, valid to "
                    f"{not_after.astimezone(ET).strftime('%Y-%m-%d %H:%M ET')}. The site renews it; "
                    "once it has expired every pilot sent there is refused.")
        elif read_at is None or now - read_at > stale:
            problem = "unreadable"
            body = (f"No reading of {name} from {reporter} "
                    + (f"since {read_at.astimezone(ET).strftime('%Y-%m-%d %H:%M ET')}" if read_at else "yet")
                    + f". Last error: {reading.get('error') or 'none recorded'}.")
        else:
            continue
        yield Detection(
            dedupe_key=_key(name, not_after, now),
            subject=f"{host}: compute element certificate {problem}",
            body_context=body,
            extra_data={"severity": SEVERITY, "host": host, "port": name.partition(":")[2],
                        "not_after": not_after.isoformat() if not_after else None,
                        "read_at": reading.get("read_at"), "error": reading.get("error")},
        )


def detect(client, params):
    warn_days = int(params.get("warn_days", 7))
    timeout = int(params.get("timeout_s", 8))
    now = datetime.now(timezone.utc)
    yield from _compute_elements(client, params, now, warn_days)
    expiry_only = {h for h, _ in _targets(
        params.get("expiry_only_hosts", PARAMS["expiry_only_hosts"]))}
    for host, port in _targets(params.get("hosts", PARAMS["hosts"])):
        key = f"cert:{host}:{port}"
        label = host if port == 443 else f"{host}:{port}"
        try:
            leaf, chain = _served_chain(host, port, timeout)
            facts = _cert_facts(leaf, timeout)
        except Exception as e:  # noqa: BLE001 - the failure is the finding
            yield Detection(
                dedupe_key=key,
                subject=f"{label}: certificate unreadable ({e})",
                body_context=(
                    f"The TLS handshake with {label} did not yield a "
                    f"certificate: {e}. Until it does, expiry cannot be "
                    "judged; the host or its web service may be down."),
                extra_data={"severity": SEVERITY, "host": host,
                            "port": port, "error": str(e)[:300]},
            )
            continue
        days_left = (facts["not_after"] - now).total_seconds() / 86400
        expiry = facts["not_after"].astimezone(ET).strftime("%Y-%m-%d")
        issuer = _cn(facts["issuer"])
        self_signed = _cn(facts["subject"]) == issuer
        chain_complete = self_signed or len(chain) > 1
        chain_missing = not chain_complete and host not in expiry_only
        dated = _expiry_problem(facts["not_after"], now, warn_days)
        problems = [dated] if dated else []
        if chain_missing:
            problems.append("served without its intermediate")
        if not problems:
            continue
        yield Detection(
            dedupe_key=_key(f"{host}:{port}", facts["not_after"], now),
            subject=f"{label}: certificate {'; '.join(problems)}",
            body_context=(
                f"Certificate for {label}, issued by {issuer}, valid to "
                f"{expiry}. "
                + ("Renew the host certificate; the event clears on the "
                   "tick after the new certificate is served. "
                   if days_left <= warn_days else "")
                + ("The server sends only the leaf, so a browser without "
                   "the grid CA bundle cannot verify it; include the "
                   "intermediate in the served chain. "
                   if chain_missing else "")),
            extra_data={"severity": SEVERITY, "host": host, "port": port,
                        "days_left": round(days_left, 1),
                        "not_after": facts["not_after"].isoformat(),
                        "issuer": issuer,
                        "chain_complete": chain_complete},
        )
