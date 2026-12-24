#!/usr/bin/env python3
"""
In-job per-row dispatcher for the client-API EVGEN production path.

This runs *inside* the PanDA job (in the eic_xl container), shipped in the
submission sandbox by the submit-evgen-task doer. PanDA expands the task's
``%RNDM`` into a per-job ``${SEQNUMBER}`` (1-based); this reads the matching
row of the one sandbox'd CSV and hands it to the ePIC production payload.

It is our owned equivalent of job_submission_condor/scripts/submit_panda.py
(spec only — never run from that repo); the CSV row shape
(``file,ext,nevents,ichunk[,start]``) and the payload entry point
(``/opt/campaigns/hepmc3/scripts/run.sh``) are the fixed contract with the
payload. The payload's run.sh sources ``environment*.sh`` from the unpacked
sandbox itself, so no env is set here.

Usage (as PanDA expands it):  evgen_job_dispatcher.py <SEQNUMBER> <csv_base>

Canary probe mode:  evgen_job_dispatcher.py canary [payload_seconds]
The site-canary probe task ships this same dispatcher in its sandbox —
one runner for production and probe jobs — beside the vendored canary
kit/ (package + prmon). The canary branch runs the landing kit as the
payload and ships the landing report both ways: embedded in
jobReport.json, which the pilot lifts into the PanDA job metadata
(written on success and failure alike — site attribute reporting), and
to stdout between CANARY-REPORT markers, collectable from the job log.
"""
import csv
import json
import os
import subprocess
import sys
from collections import deque
from itertools import islice

# The payload travels in the sandbox as payload/ (the epicprod payload,
# swf-epicprod swf_epicprod/payload, shipped by the submit doer from the
# frozen release; docs/EPICPROD_PAYLOAD.md). The container supplies the
# software stack only; no script the job runs comes from it.
PAYLOAD_SUBDIR = "payload"

# run.sh's coded exits (its explicit `exit N` failure sites).
EXIT_MSGS = {65: "output validation failed", 78: "Rucio registration failed",
             79: "output name held by a failed earlier attempt; rerun the "
                 "residual as a new try",
             80: "landing declined: the catalog or the input door could not "
                 "be reached from this worker",
             82: "event generation failed; nothing downstream ran"}


def payload_version(workdir):
    """The first line of the sandbox payload's VERSION file, or ''."""
    try:
        with open(os.path.join(workdir, PAYLOAD_SUBDIR, "VERSION")) as f:
            return f.readline().strip()
    except OSError:
        return ""


def write_job_report(rc, workdir, extra=None):
    """Write jobReport.json for the pilot to ship with the job record.

    The pilot reads this file from the job workdir and sends the whole
    object with the final job update as job metadata; the epic pilot
    plugin additionally stores a nonzero exitCode and exitMsg in the job
    record (exeErrorCode/exeErrorDiag). On failure the message is the
    payload's last ERROR line when one is found in the pilot-captured
    payload output, else the coded-exit description. ``extra`` fields
    merge into the report object — the canary mode ships its landing
    report this way. Never raises and never alters the payload exit
    code.
    """
    if rc == 0:
        msg = "ok"
    else:
        msg = EXIT_MSGS.get(rc, f"payload exited {rc}")
        for name in ("payload.stdout", "payload.stderr"):
            try:
                with open(os.path.join(workdir, name), "rb") as f:
                    lines = (f.read()[-65536:]
                             .decode(errors="replace").splitlines())
                err = [ln.strip() for ln in lines
                       if ln.strip().startswith("ERROR")]
                if err:
                    msg = err[-1]
                    break
            except OSError:
                continue
    body = {"exitCode": rc, "exitMsg": msg[:500]}
    # The payload's own report (payload-report.json, written by the
    # payload's EXIT trap on every run: events requested, simulated and
    # reconstructed, per-stage wall and prmon CPU and memory, output
    # sizes, the registration outcome) rides under ``payload``, and the
    # reconstructed count as ``nEvents`` for the job record
    # (swf-epicprod docs/EPICPROD_PAYLOAD.md, payload reporting).
    payload = read_payload_report(workdir)
    if payload is not None:
        body["payload"] = payload
        reco = (payload.get("events") or {}).get("reconstructed")
        if isinstance(reco, int):
            body["nEvents"] = reco
        # The payload refreshes this file as it runs, so the metrics it
        # declares ride the pilot's heartbeats; this final write is the
        # authoritative one and must carry them forward rather than erase
        # what the heartbeats were reporting.
        metrics = payload.get("jobMetrics")
        if isinstance(metrics, dict):
            body["jobMetrics"] = metrics
    if extra:
        body.update(extra)
    try:
        with open(os.path.join(workdir, "jobReport.json"), "w") as f:
            json.dump(body, f)
        print(f"jobReport.json written: exitCode={rc} exitMsg={msg[:500]}"
              + (f" nEvents={body['nEvents']}" if "nEvents" in body else ""))
    except OSError as e:
        print(f"jobReport.json not written: {e}", file=sys.stderr)


def read_payload_report(workdir):
    """The payload report the run left in the work directory, or None;
    an unreadable report is said on stderr, never raised."""
    path = os.path.join(workdir, "payload-report.json")
    if not os.path.exists(path):
        print("no payload report found", file=sys.stderr)
        return None
    try:
        with open(path) as f:
            report = json.load(f)
    except (OSError, ValueError) as e:
        print(f"payload report not readable: {e}", file=sys.stderr)
        return None
    if not isinstance(report, dict):
        print("payload report is not a JSON object", file=sys.stderr)
        return None
    return report


def run_canary(payload_seconds, workdir):
    """Canary probe branch: the landing kit is the payload (site-canary
    PLAN.md increment 8). The sandbox carries kit/ — the vendored canary
    package and the prmon binary — and the landing report is emitted to
    stdout between CANARY-REPORT markers for collection from the job log.
    """
    kit = os.path.join(workdir, "kit")
    env = dict(os.environ)
    env["CANARY_PRMON"] = os.path.join(kit, "prmon")
    env["PYTHONPATH"] = kit + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, "-m", "canary", "landing",
         "--payload-seconds", str(payload_seconds),
         "-o", "landing-report.json"],
        text=True, env=env)
    landing = None
    report_text = None
    try:
        with open(os.path.join(workdir, "landing-report.json")) as f:
            report_text = f.read()
        landing = json.loads(report_text)
    except (OSError, ValueError) as e:
        print(f"landing report not readable: {e}", file=sys.stderr)
    print("CANARY-REPORT-BEGIN", flush=True)
    if report_text:
        print(report_text, flush=True)
    print("CANARY-REPORT-END", flush=True)
    # A probe that reached this point has done its job: delivering the
    # report. It exits success whatever the landing kit returned, so the
    # pilot ships jobReport.json as job metadata (the server keeps
    # metadata for finished jobs only), and the verdict is read from the
    # report, which carries the kit's own exit code. The stdout markers
    # above are the fallback copy.
    canary = dict(landing) if landing else {}
    canary["kit_exit_code"] = result.returncode
    if landing is None:
        canary["error"] = "landing report not produced"
    write_job_report(0, workdir, extra={"canary": canary})
    return 0


def replaced_copies(n, csv_base, workdir):
    """The file with the earlier copies manifest row ``n``'s output
    replaces, or '' when it replaces none: the row's own line of the
    sandbox's ``<csv_base>.replaces``, written alone for the payload
    (swf-epicprod docs/EPICPROD_PAYLOAD.md, item 34). A list that cannot be
    read replaces nothing."""
    try:
        with open(f"{csv_base}.replaces") as f:
            line = next((ln for ln in f if ln.split("\t", 1)[0] == str(n)), None)
        if line is None:
            return ""
        names = json.loads(line.split("\t", 1)[1])
        path = os.path.join(workdir, "replaces.json")
        with open(path, "w") as f:
            json.dump(names, f)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, IndexError) as e:
        print(f"Error: replaced copies of row {n} not read, none is taken out: {e}", file=sys.stderr)
        return ""
    print(f"row {n} replaces {len(names)} earlier file(s)")
    return path


def run_row(n, csv_base, workdir, extra_env=None):
    """Run manifest row ``n`` (1-based) through the sandbox payload.
    Returns (payload exit code, the row) or (1, None) when the row cannot
    be read."""
    # PanDA SEQNUMBER is 1-based; the CSV is 0-indexed. Read only the
    # requested row, never the whole manifest.
    csv_index = n - 1
    with open(f"{csv_base}.csv") as f:
        reader = csv.reader(f)
        row = next(islice(reader, csv_index, csv_index + 1), None)
    if row is None:
        print(f"Error: row {n} not found in {csv_base}.csv", file=sys.stderr)
        return 1, None
    if len(row) < 4:
        print(f"Error: malformed CSV row {n}: {row!r}", file=sys.stderr)
        return 1, None
    file_path, ext, nevents, ichunk = row[0], row[1], row[2], row[3]
    # The short last chunk of a file carries its start, the zero-based
    # position of its first event in the file (swf-epicprod
    # JEDI_INTEGRATION.md, Components); run.sh takes it as
    # EPICPROD_SKIP_EVENTS. Every other row starts at ichunk x nevents,
    # which run.sh computes itself.
    start = row[4].strip() if len(row) > 4 else ""
    if start and not start.isdigit():
        print(f"Error: malformed start in CSV row {n}: {row!r}", file=sys.stderr)
        return 1, None
    # A trial runs the manifest row for real but small (docs/PCS.md,
    # Trials): same input, same payload, same path, a hundred events
    # instead of ten thousand. The other trial settings — the output
    # root and the lifetime — need no code here, since the payload
    # reads them from the environment this passes through.
    trial_events = os.environ.get("TRIAL_EVENTS", "").strip()
    if trial_events:
        print(f"trial run: {trial_events} events instead of {nevents}")
        nevents = trial_events
    payload_run = os.path.join(workdir, PAYLOAD_SUBDIR, "run.sh")
    print(f"epicprod payload {payload_version(workdir) or '(no VERSION)'}: "
          f"{payload_run}")
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    if start:
        env["EPICPROD_SKIP_EVENTS"] = start
        print(f"row {n} starts at event {start} of its file")
    replaces = replaced_copies(n, csv_base, workdir)
    if replaces:
        env["EPICPROD_SWITCH_REPLACES"] = replaces
    # A reproduction's reference run matches the production queue's memory
    # (SEGFAULT_DIAGNOSIS.md, Reproduction): CANARY_MEM_LIMIT_MB puts an
    # address-space limit on the payload and everything it starts.
    preexec = None
    mem_limit_mb = env.get("CANARY_MEM_LIMIT_MB", "").strip()
    if mem_limit_mb.isdigit() and int(mem_limit_mb) > 0:
        import resource
        limit = int(mem_limit_mb) * 1024 * 1024

        def preexec():
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        print(f"payload address-space limit: {mem_limit_mb} MB (RLIMIT_AS)")
    # The payload prepends the JLab xrootd path to EVGEN/<file>; pass the
    # EVGEN-relative path, extension, event count and chunk index through.
    result = subprocess.run(
        [payload_run, f"EVGEN/{file_path}", ext, nevents, ichunk],
        text=True, env=env, preexec_fn=preexec,
    )
    return result.returncode, row


# Payload canary (site-canary IMPLEMENTATION.md, Payload canaries): the
# production payload on one manifest row under the canary account, its
# outputs in one flat dataset under epic:/TEST/ that removes itself.
CANARY_DATASET_ROOT = "TEST/canary"
CANARY_LIFETIME_S = 7 * 86400


def _read_stages(path):
    """The payload's stage log as [{stage, status, at, detail}], in order."""
    stages = []
    try:
        with open(path) as f:
            for line in f:
                parts = line.strip().split(" ", 3)
                if len(parts) >= 3:
                    stages.append({"at": parts[0], "stage": parts[1],
                                   "status": parts[2],
                                   "detail": parts[3] if len(parts) > 3 else ""})
    except OSError:
        pass
    return stages


def _payload_output(workdir):
    """The tail of the payload's captured stdout, as text."""
    try:
        with open(os.path.join(workdir, "payload.stdout"), "rb") as f:
            return f.read()[-1048576:].decode(errors="replace")
    except OSError:
        return ""


def _loaded_metadata(text):
    """The last 'Loaded metadata: {...}' block the registration printed,
    parsed, or None."""
    idx = text.rfind("Loaded metadata: {")
    if idx < 0:
        return None
    start = text.index("{", idx)
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except ValueError:
                    return None
    return None


def run_payload_canary(csv_base, stamp, workdir):
    """Payload canary: manifest row 1 through the production payload with
    its outputs directed to epic:/TEST/canary/<stamp>, a seven-day
    lifetime on what it registers, and no log upload. The verdict
    material rides in jobReport.json under ``canary``: the payload exit
    code, the stage log, the events processed, the registration
    metadata, the DIDs registered. Exits 0 whatever the payload did, so
    the pilot ships the report as job metadata (kept for finished jobs
    only); the verdict is read from the report, never from the exit."""
    dataset = f"{CANARY_DATASET_ROOT}/{stamp}"
    stages_log = os.path.join(workdir, "payload-stages.log")
    rc, row = run_row(1, csv_base, workdir, extra_env={
        "CANARY_OUTPUT_DATASET": dataset,
        "CANARY_LIFETIME_S": str(CANARY_LIFETIME_S),
        "PAYLOAD_STAGES_LOG": stages_log,
    })
    stages = _read_stages(stages_log)
    text = _payload_output(workdir)
    requested = None
    if row and str(row[2]).strip().isdigit():
        requested = int(row[2])
    # The events processed are the reconstructed count of the payload's
    # report (write_job_report carries the whole report as well).
    payload = read_payload_report(workdir) or {}
    produced = (payload.get("events") or {}).get("reconstructed")
    canary = {
        "kind": "payload",
        "stamp": stamp,
        "dataset": f"epic:/{dataset}",
        "payload_version": payload_version(workdir),
        "payload_exit_code": rc,
        "fatal": payload.get("fatal"),
        "manifest_row": row,
        "requested_events": requested,
        "events_processed": produced if isinstance(produced, int) else None,
        "stages": stages,
        "dids": [s["detail"] for s in stages
                 if s["stage"] == "registration" and s["status"] == "ok"
                 and s["detail"]],
        "metadata": _loaded_metadata(text),
    }
    write_job_report(0, workdir, extra={"payload_version": canary["payload_version"],
                                        "canary": canary})
    return 0


# Event Service (swf-epicprod NODE_EVENT_DISPATCHER.md): the pilot's
# generic executor hands event ranges over a yampl channel it names in
# PILOT_EVENTRANGECHANNEL; the node harness shipped with the payload
# (payload/es/es_harness.py) takes them, keeps ES_SLOTS slot containers
# fed and reports each range's outcome; this mode starts it and writes
# the job report from its summary. The pilot runs an Event Service
# payload outside the job's container, so the harness runs here, in the
# pilot's environment, and starts the task's image itself, one long-lived
# container per slot. The harness's work tree sits one level above
# runGen's workDir, which runGen removes when the payload exits, before
# the pilot tars the receipts the ranges were reported with.
ES_WORK_DIR = "es_work"


def _cgroup_cpu_quota():
    """The CPUs the container's CPU quota allows (a Kubernetes pod's CPU
    limit is a CFS quota, not a set of cores, so nproc reads the whole
    node), rounded down; None where no quota is set."""
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:                  # cgroup v2
            quota, period = f.read().split()[:2]
        if quota != "max":
            return max(1, int(int(quota) / int(period)))
        return None
    except (OSError, ValueError):
        pass
    try:                                                            # cgroup v1
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") as f:
            quota = int(f.read().strip())
        with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us") as f:
            period = int(f.read().strip())
        return max(1, int(quota / period)) if quota > 0 else None
    except (OSError, ValueError):
        return None


def es_slot_count():
    """The node harness's slot count and where it came from. A number in
    ES_SLOTS is used as given; ``auto`` (or unset) takes it from the node
    the job landed on, so a queue need not declare its size: the
    launcher's or pod's ATHENA_PROC_NUMBER first (the pilot sizes its range
    fetches by the same number), then the container's CPU quota, then the
    cores the job may run on."""
    value = os.environ.get("ES_SLOTS", "auto").strip().lower()
    if value not in ("", "auto"):
        return max(1, int(value)), "ES_SLOTS"
    try:
        n = int(os.environ.get("ATHENA_PROC_NUMBER", "0"))
        if n > 0:
            return n, "ATHENA_PROC_NUMBER"
    except ValueError:
        pass
    quota = _cgroup_cpu_quota()
    if quota:
        return quota, "cpu quota"
    return len(os.sched_getaffinity(0)), "cores available"


def run_event_service(csv_base, stamp, workdir, channel, production=False):
    """Run the same ES harness with ordinary production or expiring canary
    outputs. Range outcomes and closes remain in the job report."""
    name = channel or os.environ.get("PILOT_EVENTRANGECHANNEL")
    if not name:
        print("ERROR: no range channel (argument or PILOT_EVENTRANGECHANNEL): "
              "not an Event Service job", file=sys.stderr)
        return 2
    image = os.environ.get("ES_PAYLOAD_IMAGE", "").strip()
    if not image:
        print("ERROR: ES_PAYLOAD_IMAGE names no container image", file=sys.stderr)
        return 2
    if production or os.environ.get('ES_WORKER_PROXY') == '1':
        # Materialize the native pilot's credential only on the worker, at
        # the path named by the sandbox environment. It never enters the cache.
        import shutil
        proxy = os.environ.get('PILOT_X509_USER_PROXY', '')
        if not proxy or not os.path.isfile(proxy):
            print('ERROR: native worker proxy is unavailable', file=sys.stderr)
            return 2
        target = os.path.join(workdir, 'worker-proxy')
        shutil.copyfile(proxy, target)
        os.chmod(target, 0o600)
    dataset = (os.environ.get('ES_OUTPUT_DATASET', '').lstrip('/') if production
               else f"{CANARY_DATASET_ROOT}/{stamp}")
    # A trial's RECO is under its own root (swf-epicprod docs/PCS.md, Trials).
    trial_root = os.environ.get('TRIAL_OUTPUT_ROOT', '').strip('/')
    if production and not (dataset.startswith('RECO/')
                           or (trial_root and dataset == f'{trial_root}/RECO')):
        print('ERROR: production ES requires its declared RECO output dataset', file=sys.stderr)
        return 2
    work = os.path.join(os.path.dirname(workdir), ES_WORK_DIR)
    summary_path = os.path.join(work, "es_summary.json")
    os.makedirs(work, exist_ok=True)
    slots, slots_from = es_slot_count()
    print(f"event service: {slots} slots ({slots_from})", flush=True)
    cmd = [sys.executable, os.path.join(workdir, PAYLOAD_SUBDIR, "es", "es_harness.py"),
           "--slots", str(slots), "--work", work,
           "--sandbox", workdir, "--image", image, "--csv-base", csv_base,
           "--stamp", stamp, "--channel", name, "--summary", summary_path,
           "--env", f"PANDAID={os.environ.get('PANDAID', '')}"]
    if not production:
        cmd += ["--env", f"CANARY_OUTPUT_DATASET={dataset}",
                "--env", f"CANARY_LIFETIME_S={CANARY_LIFETIME_S}"]
    for key in ("ES_DEADLINE_S", "ES_MARGIN_S"):
        if os.environ.get(key):
            cmd += [f"--{key[3:].lower().replace('_', '-')}", os.environ[key]]
    print(f"event service: harness {' '.join(cmd[1:])}", flush=True)
    # The harness's stderr passes through as before; its tail is kept for the
    # job report, the one record that leaves a node whose logs are not kept
    # (a pod's work directory goes with it).
    proc = subprocess.Popen(cmd, text=True, stderr=subprocess.PIPE)
    stderr_tail = deque(maxlen=40)
    for line in proc.stderr:
        sys.stderr.write(line)
        stderr_tail.append(line.rstrip("\n"))
    proc.stderr.close()
    rc = proc.wait()
    summary = {}
    try:
        with open(summary_path) as f:
            summary = json.load(f)
    except (OSError, ValueError):
        pass
    write_job_report(0, workdir, extra={
        "payload_version": payload_version(workdir),
        "es": {"kind": "event_service", "stamp": stamp, "dataset": f"epic:/{dataset}",
               "image": image, "harness_rc": rc,
               "harness_stderr_tail": list(stderr_tail) if rc else [],
               "slots": summary.get("slots"),
               "wall_s": summary.get("wall_s"),
               "untaken_at_deadline": summary.get("untaken_at_deadline"),
               "ranges_done": summary.get("done", []),
               "ranges_failed": summary.get("failed", []),
               # With EPICPROD_SWITCH_ES_RECORD_PER_CLOSE the units of shipped
               # closes are in the report store, not here; the counts stand
               # for every unit (swf-epicprod swf_epicprod/es_records.py).
               "done_count": summary.get("done_count"),
               "failed_count": summary.get("failed_count"),
               "shipped_closes": summary.get("shipped_closes", []),
               "closes": summary.get("closes", []),
               # TEST AND DEMO ONLY (ES_PREEMPT_AT_S): the sudden end and what it cost.
               "preempted": summary.get("preempted"),
               "ranges_interrupted": summary.get("interrupted", []),
               "ranges_unshipped": summary.get("unshipped", [])}})
    return 0


def main():
    if len(sys.argv) >= 2 and sys.argv[1] in ("es", "es-production"):
        if len(sys.argv) < 4:
            print(f"Usage: {sys.argv[0]} es <csv_base> <stamp> [channel]",
                  file=sys.stderr)
            return 2
        return run_event_service(sys.argv[2], sys.argv[3],
                                 os.getcwd(), sys.argv[4] if len(sys.argv) > 4 else "",
                                 production=sys.argv[1] == 'es-production')
    if len(sys.argv) >= 2 and sys.argv[1] == "canary":
        # Canary probe job: same runner, landing-kit payload.
        payload_seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 60
        return run_canary(payload_seconds, os.getcwd())
    if len(sys.argv) >= 2 and sys.argv[1] == "payload-canary":
        # Payload canary job: same runner, production payload on row 1,
        # outputs to the expiring canary dataset named by the stamp.
        if len(sys.argv) < 4:
            print(f"Usage: {sys.argv[0]} payload-canary <csv_base> <stamp>",
                  file=sys.stderr)
            return 2
        return run_payload_canary(sys.argv[2], sys.argv[3], os.getcwd())
    if len(sys.argv) < 3:
        print(f"Usage: {sys.argv[0]} <SEQNUMBER> <csv_base>", file=sys.stderr)
        return 2
    # The pilot runs this dispatcher in the job workdir; capture it before
    # the payload runs so the report lands where the pilot looks.
    workdir = os.getcwd()
    rc, _row = run_row(int(sys.argv[1]), sys.argv[2], workdir)
    # The report carries the payload version on every job; the pilot lifts
    # it into the job record on success, and the exit message on failure.
    write_job_report(rc, workdir, extra={"payload_version": payload_version(workdir)})
    return rc


if __name__ == "__main__":
    sys.exit(main())
