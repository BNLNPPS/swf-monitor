#!/usr/bin/env python3
"""
Run one credentialed PanDA task operation for an existing JEDI task.

The web tier only queues these requests. This doer sources the PanDA client
environment, uses the cached production token, and calls the PanDA client API.

Before any retry-class operation it reopens the task's closed BNL Rucio
datasets (the PanDA-registered log datasets): PanDA closes them at task
finalization and the gen-VO JEDI plugins, unlike ATLAS's, never reopen them,
so a post-final retry otherwise fails every log registration (DDM error 200,
"is closed"). The reopen runs in this outer process under the invoking venv
(rucio client + X509_USER_PROXY); its report is merged into the result JSON.

Retry-class operations are refused when the task's sandbox tarball is no
longer in the server cache (checked against the task's stored parameters and
a HEAD of the cache URL): every generated job would fail its pre-process
download, so the retry is reported refused with a resubmit recommendation
instead of being sent. --force-retry bypasses the guard.

A failure retry of an Event Service task is also refused where it would make
events a second time: a later attempt of the PCS task was given them, or PanDA
no longer holds the record of what an aborted task made
(monitor_app/panda/es_retry.py). It is refused too when that cannot be
checked. --force-retry does not bypass this guard. An attempt increase needs
no such check: PanDA accepts it for running tasks only.

Reassign moves a task's remaining work to another queue (--site, --mode
soft by default): JEDI kills the task's jobs not yet running, holding or
transferring (code 51, closed/toreassign), sets the task's site, and
regenerates that work there; running jobs finish where they are. The
operation is verified when the task names the target site and has left
'toreassign' and 'reassigning'; the attempt each killed job cost is then
repaid. A large task stays in those states longer than the first wait;
reassign_settle then watches it, without sending anything, and repays when
JEDI is done. A paused task is resumed before it is moved: moved while
paused, it ends in 'reassigning', which nothing on the ePIC JEDI releases
(_resume_before_move).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time


DEFAULT_PCLIENT_SETUP = os.path.expanduser("~/pclient/run/setup.sh")
DEFAULT_AUTH_VO = "EIC.production"

# Single-op verbs whose PanDA acceptance is followed by task-state
# verification. Single-op retry_failures keeps its fire-and-report
# behavior for the compose page; batch retry_failures verifies.
STATE_CHANGE_OPERATIONS = ("pause", "resume", "finish")
BATCH_OPERATIONS = ("pause", "resume", "retry_failures", "finish", "reassign")
# A retried task has left these states once JEDI acts on the command.
RETRY_TERMINAL_STATUSES = (
    "finished", "failed", "done", "exhausted", "aborted", "broken")

# Operations that make JEDI generate new jobs against the task's existing
# datasets; these get the reopen-before-retry pass.
RETRY_OPERATIONS = ("retry_failures", "increase_attempts")
# BNL Rucio connection for the reopen pass, same env convention as
# cache-payload-log.py; the agent's production.env provides the values.
RUCIO_URL = os.environ.get("RUCIO_URL", "https://nprucio01.sdcc.bnl.gov:443")
RUCIO_ACCOUNT = os.environ.get("RUCIO_ACCOUNT", "panda")
RUCIO_VO = os.environ.get("RUCIO_VO", "eic")
RUCIO_SCOPE = os.environ.get("RUCIO_SCOPE", "group.EIC")
X509_PROXY = os.environ.get("X509_USER_PROXY", "/data/wenauseic/longproxy-for-rucio")
# A reopened dataset gets a fresh lifetime so a retried task's logs do not
# expire on the original registration-time clock (PanDA registers with 30d).
REOPENED_LIFETIME_DAYS = 30


def _log(msg):
    print(msg, file=sys.stderr, flush=True)


def _reopen_task_datasets(jedi_task_ids):
    """Reopen the closed BNL Rucio datasets of tasks about to be retried.

    Datasets are found by their task_id metadata (exact, set by PanDA at
    registration — never by name pattern, which collides across minQ2
    siblings). Each closed dataset is reopened and given a fresh lifetime.
    Failures are reported, never raised: the retry proceeds and the report
    lands in the operation record for the operator to see.
    """
    report = {"tasks": {}, "reopened": 0, "ok": True}
    try:
        from rucio.client import Client
    except ImportError as e:
        report["ok"] = False
        report["error"] = f"rucio client unavailable in {sys.executable}: {e}"
        _log(f"WARNING: dataset reopen skipped: {report['error']}")
        return report
    try:
        client = Client(
            rucio_host=RUCIO_URL, auth_host=RUCIO_URL, account=RUCIO_ACCOUNT,
            auth_type="x509_proxy", creds={"client_proxy": X509_PROXY},
            ca_cert=None, vo=RUCIO_VO)
        client.whoami()
    except Exception as e:
        report["ok"] = False
        report["error"] = f"BNL Rucio auth failed: {e}"
        _log(f"WARNING: dataset reopen skipped: {report['error']}")
        return report
    for jedi_task_id in jedi_task_ids:
        entry = {"datasets": [], "reopened": [], "errors": []}
        report["tasks"][str(jedi_task_id)] = entry
        try:
            names = list(client.list_dids(
                scope=RUCIO_SCOPE, filters={"task_id": int(jedi_task_id)},
                did_type="dataset"))
        except Exception as e:
            entry["errors"].append(f"list_dids failed: {e}")
            report["ok"] = False
            _log(f"WARNING: dataset lookup failed for task {jedi_task_id}: {e}")
            continue
        entry["datasets"] = names
        for name in names:
            try:
                meta = client.get_metadata(scope=RUCIO_SCOPE, name=name)
                if meta.get("is_open") is False:
                    client.set_status(scope=RUCIO_SCOPE, name=name, open=True)
                    client.set_metadata(
                        scope=RUCIO_SCOPE, name=name, key="lifetime",
                        value=REOPENED_LIFETIME_DAYS * 86400)
                    entry["reopened"].append(name)
                    report["reopened"] += 1
                    _log(f"reopened closed dataset for task {jedi_task_id}: "
                         f"{RUCIO_SCOPE}:{name}")
            except Exception as e:
                entry["errors"].append(f"{name}: {e}")
                report["ok"] = False
                _log(f"WARNING: reopen failed for {RUCIO_SCOPE}:{name}: {e}")
    return report


def _es_retry_refusals(jedi_task_ids):
    """{task: (kind, reason)} of the retries not to send because they would
    make Event Service events twice; every task when that cannot be checked."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "swf_monitor_project.settings")
        import django
        django.setup()
        from monitor_app.panda.es_retry import refusals
        return {task: ("events_made_twice", reason)
                for task, reason in refusals(jedi_task_ids).items()}
    except Exception as exc:  # noqa: BLE001
        reason = ("could not check whether the retry would make Event Service "
                  f"events twice ({type(exc).__name__}: {exc}); nothing was sent")
        return {task: ("events_not_checked", reason) for task in jedi_task_ids}


def _merge_reopen_report(stdout_text, report):
    """Inject the reopen report into the doer's final JSON output line.

    The inner pclient process prints one JSON line; the agent parses the
    last stdout line. If the merge cannot parse that line, the original
    stdout is returned untouched and the report goes to stderr instead —
    the report is never silently dropped.
    """
    lines = stdout_text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if not lines[index].strip():
            continue
        try:
            payload = json.loads(lines[index])
        except ValueError:
            break
        payload["dataset_reopen"] = report
        lines[index] = json.dumps(payload, default=str)
        return "\n".join(lines) + ("\n" if stdout_text.endswith("\n") else "")
    _log(f"WARNING: could not merge dataset reopen report into result JSON; "
         f"report: {json.dumps(report, default=str)}")
    return stdout_text


def _run_inside_pclient(args):
    payload = {
        "operation": args.operation,
        "jedi_task_id": args.jedi_task_id,
        "increase": args.increase,
        "new_parameters": args.new_parameters,
        "verify_timeout": args.verify_timeout,
        "poll_interval": args.poll_interval,
        "send_interval": args.send_interval,
        "items": args.items,
        "refused": getattr(args, "refused", None) or {},
        "force": bool(getattr(args, "force_retry", False)),
        "site": args.site,
        "mode": args.mode,
    }
    with tempfile.TemporaryDirectory(prefix="panda-task-operation.") as tmpdir:
        payload_path = os.path.join(tmpdir, "payload.json")
        runner = os.path.join(tmpdir, "run.sh")
        with open(payload_path, "w") as f:
            json.dump(payload, f)
        with open(runner, "w") as f:
            f.write("#!/bin/bash\nset -e\n")
            f.write(f"source {args.pclient_setup}\n")
            f.write(f"export PANDA_AUTH_VO={args.auth_vo}\n")
            f.write(f"python3 {os.path.abspath(__file__)} --inside-pclient --payload {payload_path}\n")
        try:
            p = subprocess.run(["bash", runner], capture_output=True, text=True,
                               timeout=args.timeout)
        except subprocess.TimeoutExpired:
            _log(f"ERROR: PanDA operation timed out after {args.timeout}s")
            return 4
    stdout_text = p.stdout or ""
    if getattr(args, "reopen_report", None) is not None and stdout_text:
        stdout_text = _merge_reopen_report(stdout_text, args.reopen_report)
    if stdout_text:
        print(stdout_text, end="")
    if p.stderr:
        print(p.stderr, end="", file=sys.stderr)
    return p.returncode


def _inside_pclient(payload_path):
    from pandaclient import Client, panda_api

    with open(payload_path) as f:
        payload = json.load(f)

    client = panda_api.get_api()
    operation = payload["operation"]
    jedi_task_id = int(payload["jedi_task_id"])

    if payload.get("items"):
        output = _run_batch_panda_operations(
            Client,
            operation,
            payload["items"],
            verify_timeout=float(payload.get("verify_timeout") or 90),
            poll_interval=float(payload.get("poll_interval") or 5),
            send_interval=float(payload.get("send_interval") or 1),
            new_parameters=payload.get("new_parameters") or None,
            site=str(payload.get("site") or ""),
            mode=str(payload.get("mode") or "soft"),
            client=client,
            refused=payload.get("refused") or {},
        )
        print(json.dumps(output, default=str))
        return 0

    if operation in RETRY_OPERATIONS and not payload.get("force"):
        available, detail = _sandbox_available(Client, jedi_task_id)
        if available is False:
            _log(f"ERROR: refused {operation} on {jedi_task_id}: {detail}")
            print(json.dumps({
                "operation": operation, "jedi_task_id": jedi_task_id,
                "ok": False, "refused": "sandbox_purged",
                "diagnostic": detail, "result": None,
            }, default=str))
            return 1
        if available is None:
            _log(f"NOTE: sandbox check inconclusive for {jedi_task_id}: {detail}")

    if operation == "reassign":
        return _reassign(Client, client, jedi_task_id, payload)
    if operation == "reassign_settle":
        return _reassign_settle(Client, client, jedi_task_id, payload)

    if operation == "increase_attempts":
        result = client.increase_attempt_nr(jedi_task_id, int(payload.get("increase") or 1))
    elif operation == "retry_failures":
        new_parameters = payload.get("new_parameters") or None
        if new_parameters is None:
            observed, _diag = _panda_task_status(
                Client.getTaskStatus(jedi_task_id, False))
            if observed == "aborted":
                new_parameters = _reactivation_params(Client, jedi_task_id)
        result = client.retry_task(jedi_task_id, new_parameters=new_parameters)
    elif operation == "finish":
        result = Client.finishTask(jedi_task_id, False)
    elif operation in ("pause", "resume"):
        action = Client.pauseTask if operation == "pause" else Client.resumeTask
        result = action(jedi_task_id, False)
    else:
        raise ValueError(f"unknown operation {operation!r}")

    ok, diagnostic = _panda_result_ok(result)
    if operation == "retry_failures":
        ok = _retry_accepted(ok, diagnostic)
    output = {
        "operation": operation,
        "jedi_task_id": jedi_task_id,
        "ok": ok,
        "diagnostic": diagnostic,
        "result": result,
    }
    if operation in STATE_CHANGE_OPERATIONS:
        output["accepted"] = ok
        output["verified"] = False
        output["observed_status"] = ""
        if ok:
            deadline = time.monotonic() + float(payload.get("verify_timeout") or 90)
            poll_interval = max(1.0, float(payload.get("poll_interval") or 5))
            while True:
                status_result = Client.getTaskStatus(jedi_task_id, False)
                observed_status, status_diagnostic = _panda_task_status(status_result)
                if observed_status:
                    output["observed_status"] = observed_status
                    if _task_state_verified(operation, observed_status):
                        output["verified"] = True
                        break
                else:
                    output["status_diagnostic"] = status_diagnostic
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll_interval)
    print(json.dumps(output, default=str))
    if not ok:
        _log(f"ERROR: PanDA returned failure for {operation} on {jedi_task_id}: {diagnostic}")
        return 1
    return 0


def _task_site_and_status(Client, jedi_task_id):
    """The task's JEDI site and status from the server's detailed task
    info (the JEDI_Tasks row). ('', '', diagnostic) when unreadable."""
    try:
        status, output = Client.get_task_details_json(jedi_task_id)
    except Exception as exc:
        return "", "", f"task details unavailable: {exc}"
    if status != 0 or not isinstance(output, (list, tuple)) or not output:
        return "", "", f"task details unavailable: {output}"
    if not output[0] or not isinstance(output[1], dict):
        return "", "", f"task details refused: {output[1] if len(output) > 1 else ''}"
    row = {str(k).lower(): v for k, v in output[1].items()}
    return (str(row.get("site") or ""), str(row.get("status") or "").lower(), "")


def _send_reassign(Client, jedi_task_id, site, mode):
    """POST /v1/task/reassign through the client's transport (the client
    has no call for it); returns the client's (status, output)."""
    @Client.curl_request_decorator(endpoint="task/reassign", method="post",
                                   json_out=True, output_mode="extended")
    def reassign_task(task_id, site, mode, verbose=False):
        return {"task_id": task_id, "site": site, "mode": mode}
    return reassign_task(jedi_task_id, site, mode)


def _reassign(Client, client, jedi_task_id, payload):
    """Reassign the task to a site and verify it took (the module
    docstring states the mechanics). The client has no call for the
    endpoint, so it is made through the client's own transport.

    Each job the reassign kills returns its file to ready with its
    attemptNr bumped, so a file at its last attempt is left exhausted
    and never regenerates at the new site (verified on trial task 40354,
    2026-09-30, maxattempt 1). Once the reassign is verified, a
    one-attempt increase repays that: PanDA raises maxAttempt on the
    task's ready files, reviving the exhausted ones."""
    site = str(payload.get("site") or "").strip()
    mode = str(payload.get("mode") or "soft")
    output = {"operation": "reassign", "jedi_task_id": jedi_task_id,
              "site": site, "mode": mode, "accepted": False,
              "verified": False, "observed_status": "", "observed_site": ""}
    if not site or mode not in ("soft", "nokill", "kill"):
        output.update(ok=False, diagnostic=f"bad site {site!r} or mode {mode!r}")
        print(json.dumps(output, default=str))
        return 2
    before_site, before_status, _ = _task_site_and_status(Client, jedi_task_id)
    output["previous_site"] = before_site
    output["previous_status"] = before_status
    if before_status == "paused":
        resumed, diagnostic = _resume_before_move(Client, jedi_task_id, payload)
        output["resumed"] = resumed
        output["resume_diagnostic"] = diagnostic
        if not resumed:
            output.update(ok=False, diagnostic=f"not moved: {diagnostic}")
            print(json.dumps(output, default=str))
            _log(f"ERROR: paused task {jedi_task_id} not moved to {site}: {diagnostic}")
            return 1

    result = _send_reassign(Client, jedi_task_id, site, mode)
    ok, diagnostic = _panda_result_ok(result)
    output.update(ok=ok, accepted=ok, diagnostic=diagnostic, result=result)
    if ok:
        _settle_reassign(Client, client, jedi_task_id, site, mode, payload, output)
    print(json.dumps(output, default=str))
    if not ok:
        _log(f"ERROR: PanDA refused reassign of {jedi_task_id} to {site}: {diagnostic}")
        return 1
    return 0


# JEDI holds a reassigned task in these states while it kills the task's
# waiting jobs; a large task stays in them past the first wait.
REASSIGN_IN_PROGRESS = ("reassigning", "toreassign")


def _resume_before_move(Client, jedi_task_id, payload):
    """Resume a paused task so that it can be moved; (resumed, diagnostic).

    A command sent to a paused task clears its oldStatus, so a reassign of
    one cannot return it to its own state and leaves it in 'reassigning'.
    Only ATLAS's production watchdog releases a task from there
    (AtlasProdWatchDog.doActionForReassign); the ePIC VOs run GenWatchDog,
    which does not, and the task stays there without jobs (40856 and 40857,
    moved while paused, 2026-10-20). Resumed first, it is moved as a
    running task is: back in its own state at the target once JEDI has
    killed its waiting jobs. The resume is verified before the move is
    sent; an unverified resume stops the move."""
    try:
        ok, diagnostic = _panda_result_ok(Client.resumeTask(jedi_task_id, False))
    except Exception as exc:
        ok, diagnostic = False, str(exc)
    if not ok:
        return False, f"resume refused: {diagnostic}"
    deadline = time.monotonic() + float(payload.get("verify_timeout") or 90)
    poll_interval = max(1.0, float(payload.get("poll_interval") or 5))
    while True:
        observed, detail = _panda_task_status(Client.getTaskStatus(jedi_task_id, False))
        if observed and _task_state_verified("resume", observed):
            return True, f"resumed to {observed}"
        if time.monotonic() >= deadline:
            return False, f"resume not verified: status {observed or detail}"
        time.sleep(poll_interval)


def _settle_reassign(Client, client, jedi_task_id, site, mode, payload, output):
    """Wait, up to the payload's verify_timeout, for the task to name the
    target site and leave REASSIGN_IN_PROGRESS, then repay the attempt each
    killed job cost. Updates output in place."""
    deadline = time.monotonic() + float(payload.get("verify_timeout") or 90)
    poll_interval = max(1.0, float(payload.get("poll_interval") or 5))
    while True:
        observed_site, observed_status, detail = _task_site_and_status(
            Client, jedi_task_id)
        if detail:
            output["status_diagnostic"] = detail
        output["observed_site"] = observed_site
        output["observed_status"] = observed_status
        if (observed_site == site and observed_status
                and observed_status not in REASSIGN_IN_PROGRESS):
            output["verified"] = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)
    if output["verified"] and mode != "nokill":
        repay = client.increase_attempt_nr(jedi_task_id, 1)
        repaid, repay_diagnostic = _panda_result_ok(repay)
        output["attempts_repaid"] = repaid
        output["repay_diagnostic"] = repay_diagnostic
        if not repaid:
            _log(f"WARNING: reassign of {jedi_task_id} verified but the attempt "
                 f"repayment failed: {repay_diagnostic}; files at their last "
                 "attempt will not regenerate until attempts are increased")


def _reassign_settle(Client, client, jedi_task_id, payload):
    """Finish a reassign PanDA accepted but that was not verified within
    the first wait: no request is sent; the task is watched until JEDI has
    moved it, and the attempts are then repaid (_settle_reassign)."""
    site = str(payload.get("site") or "").strip()
    mode = str(payload.get("mode") or "soft")
    output = {"operation": "reassign_settle", "jedi_task_id": jedi_task_id,
              "site": site, "mode": mode, "accepted": True,
              "verified": False, "observed_status": "", "observed_site": ""}
    if not site or mode not in ("soft", "nokill", "kill"):
        output.update(ok=False, diagnostic=f"bad site {site!r} or mode {mode!r}")
        print(json.dumps(output, default=str))
        return 2
    output["ok"] = True
    _settle_reassign(Client, client, jedi_task_id, site, mode, payload, output)
    print(json.dumps(output, default=str))
    return 0


_TARBALL_RE = re.compile(r"(?:jobO|sources)\.[0-9a-f-]+\.tar\.gz")
_SOURCE_URL_RE = re.compile(r'"sourceURL":\s*"([^"]+)"')


def _taskparams_payload(status, output):
    """Normalize Client.getTaskParamsMap returns.

    The client has answered both (0, params) with params the dict (or its
    JSON string) directly, and (0, [code, params]). Returns the params dict
    or JSON string, or None when unavailable.
    """
    if status != 0 or output is None:
        return None
    if isinstance(output, (list, tuple)):
        if len(output) < 2 or output[1] is None:
            return None
        return output[1]
    return output


def _sandbox_available(Client, jedi_task_id):
    """Whether the task's sandbox tarball still exists in the server cache.

    Returns (available, detail): True/False when determined, None when it
    cannot be determined (no sandbox reference in the stored parameters,
    unreadable parameters, or an unreachable cache) — the caller proceeds
    on None rather than blocking a possibly legitimate operation.
    """
    try:
        status, output = Client.getTaskParamsMap(jedi_task_id)
    except Exception as exc:
        return None, f"taskparams unavailable: {exc}"
    params = _taskparams_payload(status, output)
    if params is None:
        return None, "taskparams unavailable"
    text = params if isinstance(params, str) else json.dumps(params)
    tarballs = _TARBALL_RE.findall(text)
    sources = _SOURCE_URL_RE.findall(text)
    if not tarballs or not sources:
        return None, "no sandbox reference in task parameters"
    url = f"{sources[0]}/cache/{tarballs[0]}"
    import ssl
    import urllib.request
    request = urllib.request.Request(url, method="HEAD")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(request, timeout=15, context=context):
            return True, tarballs[0]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False, (f"sandbox tarball {tarballs[0]} is purged from "
                           f"{sources[0]} — retry cannot succeed; "
                           "resubmit the task instead")
        return None, f"cache check inconclusive: HTTP {exc.code}"
    except Exception as exc:
        return None, f"cache check inconclusive: {exc}"


def _reactivation_params(Client, jedi_task_id):
    """No-op parameter restatement that routes an aborted task through
    PanDA's reactivation path (retry with new_parameters -> incexec, the
    only retry the command gate accepts for aborted; verified live on
    task 38541). Restates the stored taskPriority verbatim so nothing
    about the task changes. Returns None when the stored parameters
    cannot be read — the caller then sends a plain retry, whose refusal
    diagnostic is recorded, rather than risking a priority change."""
    try:
        status, output = Client.getTaskParamsMap(jedi_task_id)
    except Exception as exc:
        _log(f"WARNING: getTaskParamsMap failed for {jedi_task_id}: {exc}")
        return None
    params = _taskparams_payload(status, output)
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = None
    if isinstance(params, dict) and params.get("taskPriority") is not None:
        return {"taskPriority": params["taskPriority"]}
    _log(f"WARNING: no stored taskPriority for {jedi_task_id}; "
         "cannot build reactivation params")
    return None


def _retry_accepted(ok, diagnostic):
    """Plain retry acceptance is return code 0; the reactivation path
    answers return code 3 with an explicit acceptance message."""
    if ok:
        return True
    return "reactivation accepted" in str(diagnostic or "")


def _panda_result_ok(result):
    """Interpret PanDA client (transport_status, operation_result) returns."""
    if isinstance(result, (list, tuple)) and result:
        status = result[0]
        if status != 0:
            return False, f"transport status {status}"
        if len(result) == 1:
            return True, "transport succeeded"
        payload = result[1]
        if isinstance(payload, (list, tuple)) and payload and isinstance(payload[0], bool):
            # The client's extended output mode: (success, data) on success,
            # (False, message) on failure. For the task commands the data is
            # the server's return code (0 registered, 1 server error, 2 not
            # found, 3 permission, 4 irrelevant status); a bool read as a
            # code made every accepted finish read "return code True: 0" and
            # fail (39992, 2026-09-16).
            success, data = payload[0], (payload[1] if len(payload) > 1 else None)
            if not success:
                return False, f"refused: {data}"
            if isinstance(data, bool):
                return data, f"accepted={data}"
            if isinstance(data, int):
                return data == 0, f"return code {data}"
            if isinstance(data, (list, tuple)) and data:
                code = data[0]
                message = data[1] if len(data) > 1 else ""
                return code == 0, f"return code {code}: {message}"
            return True, f"accepted: {data}"
        if isinstance(payload, (list, tuple)) and payload:
            code = payload[0]
            message = payload[1] if len(payload) > 1 else ""
            return code == 0, f"return code {code}: {message}"
        if isinstance(payload, dict):
            if "success" in payload:
                return bool(payload["success"]), payload.get("message") or str(payload)
            if "code" in payload:
                return payload.get("code") == 0, payload.get("message") or str(payload)
        if payload is None:
            return False, "operation returned None"
        return True, str(payload)
    return result is not None, str(result)


def _panda_task_status(result):
    """Interpret Client.getTaskStatus's (transport_status, status) result."""
    if not isinstance(result, (list, tuple)) or not result:
        return "", str(result)
    if result[0] != 0:
        return "", f"transport status {result[0]}"
    if len(result) < 2 or result[1] is None:
        return "", "task status unavailable"
    status = str(result[1]).strip().lower()
    if not status:
        return "", "empty task status"
    return status, ""


def _task_state_verified(operation, observed_status):
    if operation == "pause":
        return observed_status == "paused"
    if operation == "resume":
        return observed_status not in ("paused", "throttled", "staging")
    if operation == "finish":
        return observed_status in ("finishing", "passed", "finished", "done")
    if operation == "retry_failures":
        return observed_status not in RETRY_TERMINAL_STATUSES
    return False


def _run_batch_panda_operations(Client, operation, items, *, verify_timeout,
                                poll_interval, send_interval,
                                new_parameters=None, site="", mode="soft",
                                client=None, refused=None):
    """Submit scalar commands with pacing, then verify on one shared clock.

    ``new_parameters`` (retry_failures only) are task parameters the retry
    changes, e.g. ramCount and walltime: PanDA merges them into the
    task's stored parameters and re-executes the task with them (its
    reactivation path), for every task of the batch.

    ``refused`` is {task: (kind, reason)} of the tasks to report refused and
    send nothing for (``_es_retry_refusals``)."""
    actions = {
        "pause": Client.pauseTask,
        "resume": Client.resumeTask,
    }
    results = []
    for index, item in enumerate(items):
        operation_id = str(item.get("operation_id") or "")
        jedi_task_id = int(item["jedi_task_id"])
        if operation == "retry_failures":
            kind, detail = (refused or {}).get(str(jedi_task_id)) or ("", "")
            if not kind:
                available, detail = _sandbox_available(Client, jedi_task_id)
                kind = "sandbox_purged" if available is False else ""
            if kind:
                _log(f"ERROR: refused retry_failures on {jedi_task_id}: {detail}")
                results.append({
                    "operation_id": operation_id,
                    "jedi_task_id": jedi_task_id,
                    "accepted": False, "verified": False,
                    "observed_status": "", "refused": kind,
                    "diagnostic": detail, "result": None,
                })
                continue
        resumed = None
        try:
            if operation == "retry_failures":
                # An aborted task takes the reactivation path (retry with
                # new_parameters -> incexec); plain retry refuses aborted.
                # Changed resource requirements take the same path on any
                # retryable task, merged over the reactivation parameters
                # when the task is aborted.
                observed, _diag = _panda_task_status(
                    Client.getTaskStatus(jedi_task_id, False))
                params = None
                if observed == "aborted":
                    params = dict(_reactivation_params(Client, jedi_task_id))
                if new_parameters:
                    params = dict(params or {}, **new_parameters)
                if params:
                    panda_result = Client.retryTask(
                        jedi_task_id, False, newParams=params)
                else:
                    panda_result = Client.retryTask(jedi_task_id, False)
            elif operation == "finish":
                panda_result = Client.finishTask(jedi_task_id, False)
            elif operation == "reassign":
                _site, status, _detail = _task_site_and_status(Client, jedi_task_id)
                resumed, resume_diagnostic = (
                    _resume_before_move(Client, jedi_task_id, {
                        "verify_timeout": verify_timeout,
                        "poll_interval": poll_interval})
                    if status == "paused" else (None, ""))
                if resumed is False:
                    _log(f"ERROR: paused task {jedi_task_id} not moved to {site}: "
                         f"{resume_diagnostic}")
                    results.append({
                        "operation_id": operation_id,
                        "jedi_task_id": jedi_task_id,
                        "accepted": False, "verified": False,
                        "observed_status": status, "resumed": False,
                        "diagnostic": f"not moved: {resume_diagnostic}",
                        "result": None,
                    })
                    continue
                panda_result = _send_reassign(Client, jedi_task_id, site, mode)
            else:
                panda_result = actions[operation](jedi_task_id, False)
            accepted, diagnostic = _panda_result_ok(panda_result)
            if operation == "retry_failures":
                accepted = _retry_accepted(accepted, diagnostic)
        except Exception as exc:
            panda_result = None
            accepted = False
            diagnostic = str(exc)
        results.append({
            "operation_id": operation_id,
            "jedi_task_id": jedi_task_id,
            "accepted": accepted,
            "verified": False,
            "observed_status": "",
            "diagnostic": diagnostic,
            "result": panda_result,
        })
        if resumed:
            results[-1]["resumed"] = True
        if index + 1 < len(items):
            time.sleep(max(0.0, send_interval))

    pending = {index for index, result in enumerate(results)
               if result["accepted"]}
    deadline = time.monotonic() + verify_timeout
    while pending:
        for index in list(pending):
            result = results[index]
            if operation == "reassign":
                observed_site, observed_status, detail = _task_site_and_status(
                    Client, result["jedi_task_id"])
                result["observed_site"] = observed_site
                result["observed_status"] = observed_status
                if detail:
                    result["status_diagnostic"] = detail
                if (observed_site == site and observed_status
                        and observed_status not in REASSIGN_IN_PROGRESS):
                    result["verified"] = True
                    pending.remove(index)
                continue
            try:
                status_result = Client.getTaskStatus(
                    result["jedi_task_id"], False)
            except Exception as exc:
                result["status_diagnostic"] = str(exc)
                continue
            observed_status, status_diagnostic = _panda_task_status(status_result)
            if observed_status:
                result["observed_status"] = observed_status
                if _task_state_verified(operation, observed_status):
                    result["verified"] = True
                    pending.remove(index)
            elif status_diagnostic:
                result["status_diagnostic"] = status_diagnostic
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(max(1.0, poll_interval))

    # A verified move is followed by its attempt repayment (_reassign).
    if operation == "reassign" and mode != "nokill" and client is not None:
        for result in results:
            if not result.get("verified"):
                continue
            try:
                repaid, detail = _panda_result_ok(
                    client.increase_attempt_nr(result["jedi_task_id"], 1))
            except Exception as exc:
                repaid, detail = False, str(exc)
            result["attempts_repaid"] = repaid
            result["repay_diagnostic"] = detail
            if not repaid:
                _log(f"WARNING: reassign of {result['jedi_task_id']} verified but "
                     f"the attempt repayment failed: {detail}")

    return {
        "operation": operation,
        "batch": True,
        "results": results,
    }


def main():
    ap = argparse.ArgumentParser(description="Run an existing PanDA task operation.")
    ap.add_argument(
        "--operation",
        choices=["increase_attempts", "retry_failures", "pause", "resume",
                 "finish", "reassign", "reassign_settle"],
    )
    ap.add_argument("--site", default="", help="reassign: the target PanDA queue")
    ap.add_argument("--mode", default="soft", choices=["soft", "nokill", "kill"],
                    help="reassign: which jobs JEDI kills (soft: those not yet running)")
    ap.add_argument("--jedi-task-id", type=int)
    ap.add_argument("--increase", type=int, default=1)
    ap.add_argument("--new-parameters", default="", help="JSON object for retry_task new_parameters")
    ap.add_argument("--auth-vo", default=DEFAULT_AUTH_VO)
    ap.add_argument("--pclient-setup", default=DEFAULT_PCLIENT_SETUP)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--verify-timeout", type=int, default=90)
    ap.add_argument("--poll-interval", type=float, default=5)
    ap.add_argument("--send-interval", type=float, default=1)
    ap.add_argument("--force-retry", action="store_true",
                    help="bypass the purged-sandbox retry guard")
    ap.add_argument("--batch", action="store_true")
    ap.add_argument("--inside-pclient", action="store_true")
    ap.add_argument("--payload")
    args = ap.parse_args()
    args.items = []

    if args.inside_pclient:
        if not args.payload:
            _log("ERROR: --payload required with --inside-pclient")
            return 2
        return _inside_pclient(args.payload)

    if not args.operation or not args.jedi_task_id:
        if not args.batch or not args.operation:
            _log("ERROR: --operation and --jedi-task-id are required")
            return 2
    if args.batch:
        try:
            args.items = json.load(sys.stdin)
        except (ValueError, TypeError) as exc:
            _log(f"ERROR: batch stdin is not valid JSON: {exc}")
            return 2
        if not isinstance(args.items, list) or not args.items:
            _log("ERROR: batch stdin must be a non-empty JSON list")
            return 2
        if args.operation not in BATCH_OPERATIONS:
            _log("ERROR: batch mode supports "
                 + ", ".join(BATCH_OPERATIONS))
            return 2
        args.jedi_task_id = int(args.items[0]["jedi_task_id"])
    if args.operation == "reassign" and not args.site:
        _log("ERROR: reassign requires --site")
        return 2
    if args.increase < 1:
        _log("ERROR: --increase must be >= 1")
        return 2
    if args.new_parameters:
        try:
            new_parameters = json.loads(args.new_parameters)
        except ValueError as e:
            _log(f"ERROR: --new-parameters is not valid JSON: {e}")
            return 2
        if not isinstance(new_parameters, dict):
            _log("ERROR: --new-parameters must be a JSON object")
            return 2
        args.new_parameters = new_parameters
    else:
        args.new_parameters = None

    args.reopen_report, args.refused = None, {}
    if args.operation in RETRY_OPERATIONS:
        ids = ([item.get("jedi_task_id") for item in args.items]
               if args.items else [args.jedi_task_id])
        ids = [int(i) for i in ids if i]
        if args.operation == "retry_failures":
            args.refused = {str(task): why for task, why in _es_retry_refusals(ids).items()}
            if args.refused and not args.items:
                kind, detail = args.refused[str(args.jedi_task_id)]
                _log(f"ERROR: refused {args.operation} on {args.jedi_task_id}: {detail}")
                print(json.dumps({
                    "operation": args.operation, "jedi_task_id": args.jedi_task_id,
                    "ok": False, "refused": kind, "diagnostic": detail, "result": None,
                }))
                return 1
        sent = [i for i in ids if str(i) not in args.refused]
        args.reopen_report = _reopen_task_datasets(sent) if sent else None

    return _run_inside_pclient(args)


if __name__ == "__main__":
    sys.exit(main())
