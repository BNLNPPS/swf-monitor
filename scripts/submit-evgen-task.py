#!/usr/bin/env python3
"""
Submit one PCS ProdTask to PanDA via the client-API EVGEN path — the
credentialed "doer" behind the prod-ops agent's ``submit_evgen_task``
capability, and usable standalone.

This is the production reproduction of the proven condor-side recipe (eic/
job_submission_condor, spec only): a noInput+noOutput task whose containerized
payload xrootd-streams the EVGEN input from JLab and self-registers RECO to JLab
Rucio. It is the EVGEN counterpart of scripts/submit-prod-task.py (the prun
doer, now sidelined); like it, PCS stays the single source of truth — the
submission spec is *fetched* from the monitor's artifact endpoint
(``/pcs/api/prod-tasks/command/?name=<name>&fmt=evgen``), not rebuilt here.

Flow:
  1. GET the EVGEN spec for ``--task-name`` from the monitor.
  2. Create the output datasets in JLab Rucio, each with its replication
     rule and metadata, so the jobs register files into datasets that
     exist (swf-epicprod docs/RUCIO_REGISTRATION_CONTRACT.md § 2); the
     created DIDs go on the submission record.
  3. Assemble the submission sandbox (the one-row-per-job CSV manifest, the
     ``environment-*.sh`` the payload sources, the in-job dispatcher and the
     payload). It carries no credential: the job writes and registers with
     tokens from the PanDA server (swf-epicprod docs/EPICPROD_PAYLOAD.md,
     items 22 and 31).
  4. Run the submission kernel (scripts/evgen_panda_submit.py) in a shell that
     has sourced the panda-client environment, reusing the cached OIDC token
     (never deleting it, which would force an interactive device flow).
  5. Parse ``jediTaskID=<N>`` and POST it to
     ``/pcs/api/prod-tasks/record-submission/`` so the ProdTask records its
     panda_task_id and flips to 'submitted'.
  6. Best-effort: write expected output inventory from the exact submitted spec.

Every failure is surfaced (stderr + non-zero exit); nothing is swallowed. Exit
codes match submit-prod-task.py so the agent handler treats both doers alike:
0 success, 7 submitted-but-unrecorded (idempotent re-record), 8 output
datasets not created (nothing submitted), other non-zero failure.

Standalone:
    python scripts/submit-evgen-task.py --task-name <ProdTask.name>
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

RECORD_ATTEMPTS = 3
# A payload canary's task priority: above the production band, so its one
# job is dispatched ahead of the queue's production backlog.
CANARY_TASK_PRIORITY = 1000
RECORD_BACKOFF = 2          # seconds, multiplied by attempt number

DEFAULT_PCLIENT_SETUP = os.path.expanduser("~/pclient/run/setup.sh")
DEFAULT_AUTH_VO = "EIC.production"
SUBMIT_TMP_ROOT = os.path.join(os.environ.get("SWF_TMP_DIR", "/data/swf-tmp"), "submit-evgen")
BG_CONFIG_BASE = "https://eicweb.phy.anl.gov/EIC/campaigns/datasets/-/raw/{dataset_tag}/config_data"
# A developer's payload canary (swf-epicprod docs/DEVELOPING_THE_PAYLOAD.md):
# the payload of a pull request or branch, from a bare mirror of
# swf-epicprod; switches named EPICPROD_SWITCH_*; the token file shipped
# for a token-only canary.
PAYLOAD_REPO = "BNLNPPS/swf-epicprod"
PAYLOAD_SOURCE_MIRROR = os.environ.get(
    "PAYLOAD_SOURCE_MIRROR", "/opt/swf-monitor/shared/payload-sources/swf-epicprod.git")
PAYLOAD_REF_RE = re.compile(r"^(pr:\d{1,7}|(?:[A-Za-z0-9][A-Za-z0-9-]{0,38}:)?[A-Za-z0-9][A-Za-z0-9_./-]{0,199})$")
PAYLOAD_SWITCH_RE = re.compile(r"^EPICPROD_SWITCH_[A-Z0-9_]{1,60}=[A-Za-z0-9_.,:/+=-]{0,200}$")
TOKEN_SANDBOX_NAME = "bearer-token"


# The submission kernel + the in-job dispatcher live beside this doer.
HERE = os.path.dirname(os.path.abspath(__file__))
KERNEL_SCRIPT = os.path.join(HERE, "evgen_panda_submit.py")
DISPATCHER_SCRIPT = os.path.join(HERE, "evgen_job_dispatcher.py")
MANAGE_PY = os.path.join(os.path.dirname(HERE), "src", "manage.py")


def _check_destination_image(args, spec):
    """Revalidate the final site/image after canary and trial overrides."""
    try:
        raw = _api_get(args.swf_monitor_url, '/pcs/api/prod-tasks/command/',
                       {'name': args.task_name, 'fmt': 'admission',
                        'site': spec.get('site') or '',
                        'container': spec.get('containerImage') or ''}, args.token)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('detail') or body[:500]
        except ValueError:
            detail = body[:500]
        raise ValueError(f'destination admission refused: {detail}') from exc
    result = json.loads(raw)
    if (result.get('allowed') is not True or result.get('site') != spec.get('site')
            or result.get('container_image') != spec.get('containerImage')):
        raise ValueError(result.get('detail') or 'destination image admission was not confirmed')


def _payload_dir():
    """The epicprod payload as installed in this interpreter's swf_epicprod
    package (frozen into the deployed venv at deploy), shipped whole in the
    sandbox as payload/ (swf-epicprod docs/EPICPROD_PAYLOAD.md). Located
    without importing the package, which needs no Django here."""
    import importlib.util
    spec = importlib.util.find_spec("swf_epicprod")
    if spec is None or not spec.origin:
        raise RuntimeError("swf_epicprod is not installed in this interpreter")
    path = os.path.join(os.path.dirname(spec.origin), "payload")
    if not os.path.isfile(os.path.join(path, "run.sh")):
        raise RuntimeError(f"epicprod payload not found at {path}")
    return path


def _payload_version(payload_dir):
    try:
        with open(os.path.join(payload_dir, "VERSION")) as f:
            return f.readline().strip()
    except OSError:
        return ""

JEDITASKID_RE = re.compile(r"jediTaskID=(\d+)")


def _log(msg):
    print(msg, file=sys.stderr, flush=True)


def _api_get(base, path, query, token):
    url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Token {token}")
    # A rerun's spec lists every output dataset first.
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read().decode()


def _api_post_json(base, path, query, body, token, owner=None):
    url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(query)}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if owner:
        req.add_header("X-Remote-User", owner)
    if token:
        req.add_header("Authorization", f"Token {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode()


REPORTING_ENV_FILE = os.environ.get(
    "JOB_REPORTING_ENV", os.path.expanduser("~/.epic-job-reporter.env"))
# Queues whose log stage-out is an object store outside the Rucio catalog
# (swf-epicprod docs/NPPS0_TEST_QUEUE.md): the pilot puts the log in S3, the
# server then tries to register it at the queue's Rucio log storage and the
# adder fails the job on that, whatever the payload did (DDM 200, 2026-09-11,
# every reproduction on npps0). A task sent there carries no log dataset.
OBJECT_STORE_LOG_QUEUES = {"BNL_NPPS_GPU"}
# Queues that run one job at a time on the whole node, with the node's core
# count (the queue's corecount in CRIC and in its pilot queuedata). A payload
# canary there asks for every core: the pilot allows a single-core job on a
# multi-core queue only maxwdir/corecount of work directory (about 4.7 GB on
# npps0), which a large row outgrows (canary job 6608307, 2026-11-13).
WHOLE_NODE_CANARY_QUEUES = {"BNL_NPPS_GPU": 8}
REPORTING_KEYS = ("REPORT_OUT_BUCKET", "REPORT_OUT_REGION",
                  "REPORT_OUT_ACCESS_KEY_ID", "REPORT_OUT_SECRET_ACCESS_KEY",
                  "REPORT_OUT_ENDPOINT")


def _reporting_env():
    """The settings a job needs to send its report out of the worker
    (swf-epicprod docs/JOB_REPORTING.md).

    They are read from a file held by the operating account, never from
    the task specification, so the web tier and the specification carry
    no credential; this doer is the only place they enter a sandbox. A
    missing file is not an error: jobs then run without this channel,
    which is how it is turned off.
    """
    values = {}
    try:
        with open(REPORTING_ENV_FILE) as f:
            for line in f:
                line = line.strip().removeprefix("export ").strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if key in REPORTING_KEYS:
                    values[key] = value.strip().strip('"').strip("'")
    except OSError as e:
        _log(f"job reporting not configured ({REPORTING_ENV_FILE}): {e}")
        return {}
    if "REPORT_OUT_BUCKET" not in values:
        _log(f"job reporting not configured: no bucket in {REPORTING_ENV_FILE}")
        return {}
    _log(f"job reporting to {values['REPORT_OUT_BUCKET']} "
         f"({len(values)} settings from {REPORTING_ENV_FILE})")
    return values


def _stage_bg_files(env, sandbox):
    """Write, copy or fetch BG_FILES into the worker sandbox when background
    mixing uses it. PCS sends the sources JSON it holds as BG_FILES_CONTENT
    (swf-epicprod PCS_BACKGROUND_TAG.md, The sources JSON is held in PCS);
    a submission without it downloads the file from config_data."""
    content = env.pop('BG_FILES_CONTENT', None)
    bg_files = (env.get('BG_FILES') or '').strip()
    if not bg_files:
        return
    bg_base = os.path.basename(bg_files)
    if not bg_base:
        raise RuntimeError(f"invalid BG_FILES value: {bg_files!r}")
    target = os.path.join(sandbox, bg_base)

    if content:
        with open(target, "w") as f:
            f.write(content)
        _log(f"staging BG_FILES {bg_base} from PCS")
    elif os.path.isfile(bg_files):
        if os.path.abspath(bg_files) != os.path.abspath(target):
            shutil.copy(bg_files, target)
    else:
        dataset_tag = env.get('DATASET_TAG') or os.environ.get('DATASET_TAG', 'main')
        url = (
            f"{BG_CONFIG_BASE.format(dataset_tag=urllib.parse.quote(dataset_tag, safe=''))}/"
            f"{urllib.parse.quote(bg_files, safe='')}"
        )
        _log(f"staging BG_FILES from {url} (not stored in PCS)")
        urllib.request.urlretrieve(url, target)
    env['BG_FILES'] = bg_base


def _git(args, cwd=None, timeout=180):
    p = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout


def _payload_from_ref(ref, dest):
    """The payload of a pull request (pr:<N>), a branch, or a fork's branch
    (<owner>:<branch>), fetched into the bare mirror and exported at its
    commit under ``dest``. Returns (payload_dir, commit)."""
    mirror = PAYLOAD_SOURCE_MIRROR
    if not os.path.isdir(mirror):
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
        _git(["clone", "--bare", "--quiet", f"https://github.com/{PAYLOAD_REPO}.git", mirror])
    if ref.startswith("pr:"):
        source, src_ref, local = "origin", f"refs/pull/{ref[3:]}/head", f"refs/canary/pr/{ref[3:]}"
    elif ":" in ref:
        owner, branch = ref.split(":", 1)
        source = f"https://github.com/{owner}/{PAYLOAD_REPO.split('/')[1]}.git"
        src_ref, local = f"refs/heads/{branch}", f"refs/canary/fork/{owner}/{branch}"
    else:
        source, src_ref, local = "origin", f"refs/heads/{ref}", f"refs/canary/branch/{ref}"
    _git(["fetch", "--quiet", "--no-tags", source, f"+{src_ref}:{local}"], cwd=mirror)
    commit = _git(["rev-parse", local], cwd=mirror).strip()
    tar = subprocess.run(["git", "archive", commit, "swf_epicprod/payload"], cwd=mirror,
                         capture_output=True, timeout=180)
    if tar.returncode != 0:
        raise RuntimeError(f"git archive {commit[:12]}: {tar.stderr.decode(errors='replace')[:300]}")
    subprocess.run(["tar", "-x", "-C", dest], input=tar.stdout, check=True, timeout=180)
    payload_dir = os.path.join(dest, "swf_epicprod", "payload")
    if not os.path.isfile(os.path.join(payload_dir, "run.sh")):
        raise RuntimeError(f"{ref} at {commit[:12]} has no swf_epicprod/payload/run.sh")
    return payload_dir, commit


def _replaces_summary(spec):
    """What the submission's jobs are told to take out of the original
    datasets, counted: rows, files, and the seconds a copy is kept."""
    replaces = spec.get('replaces') or {}
    return {'rows': len(replaces), 'files': sum(len(names) for names in replaces.values()),
            'keep_s': int((spec.get('env') or {}).get('EPICPROD_SWITCH_REPLACED_KEEP_S') or 0)}


def _assemble_sandbox(spec, root, payload_dir=None, token_path=None):
    """Build the submission dir: spec.json + a sandbox/ holding the worker-facing
    files (manifest, env, dispatcher, payload). Returns the submission dir path.

    The kernel and spec live OUTSIDE sandbox/ so they are not shipped to the
    worker; only the worker files travel in the tarball. No credential is
    among them: the job gets its tokens from the PanDA server. A developer's
    canary ships ``payload_dir`` instead of the deployed payload, and with
    ``token_path`` ships that token as BEARER_TOKEN_FILE.
    """
    os.makedirs(root, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix=f"{spec['csvBase']}.", dir=root)
    sandbox = os.path.join(workdir, "sandbox")
    os.makedirs(sandbox)

    csv_base = spec['csvBase']
    # One-row-per-job manifest (file,ext,nevents,ichunk).
    with open(os.path.join(sandbox, f"{csv_base}.csv"), "w") as f:
        f.write("\n".join(spec['csvRows']) + "\n")

    # The earlier copies a rerun into the original datasets replaces, one
    # line per manifest row that replaces any: the row's number and its DID
    # names (swf-epicprod pcs/replaced_copies.py). A job gets its own line.
    replaces = spec.get('replaces') or {}
    if replaces:
        with open(os.path.join(sandbox, f"{csv_base}.replaces"), "w") as f:
            for number in sorted(replaces, key=int):
                f.write(f"{number}\t{json.dumps(replaces[number])}\n")
        _log(f"replaces {_replaces_summary(spec)}")

    # environment-*.sh — the payload run.sh sources it by glob.
    env = dict(spec.get('env') or {})
    if spec.get('workerProxy'):
        env['X509_USER_PROXY'] = 'worker-proxy'
        # ES closes start in a clean container and source this file again.
        # Retain the pilot identity so tokens.py can request write tokens;
        # the pilot's X.509 identity alone need not have output-door access.
        env['PILOT_X509_USER_PROXY'] = '${PWD}/worker-proxy'
    elif token_path:
        env['BEARER_TOKEN_FILE'] = TOKEN_SANDBOX_NAME
    _stage_bg_files(env, sandbox)
    # The payload runs npsim and eicrecon with the task's core count as
    # their thread count, where the image supports it (swf-epicprod
    # EPICPROD_PAYLOAD.md, Multithreading). An Event Service job's slots are
    # its parallelism; its units stay single-threaded.
    if 'nEventsPerWorker' not in spec:
        env['EPICPROD_NTHREADS'] = str(max(1, int(spec.get('payload_threads') or spec.get('nCore') or 1)))
    # Only Event Service jobs and trials carry the report key (Torre,
    # 2026-09-24): the fleet's reports tripped the bucket's growth guard on
    # 9/18. A trial is one job and the run we read, so it reports.
    if 'nEventsPerWorker' in spec or spec.get('trial'):
        env.update(_reporting_env())
    else:
        _log("job reporting off: not an Event Service task or a trial")
    with open(os.path.join(sandbox, f"environment-{csv_base}.sh"), "w") as f:
        for k, v in env.items():
            f.write(f'export {k}={v}\n')

    # In-job dispatcher (named to match spec['exec']).
    shutil.copy(DISPATCHER_SCRIPT, os.path.join(sandbox, "evgen_job_dispatcher.py"))
    # A worker proxy is copied from the native pilot on the worker, never
    # uploaded.
    if token_path and not spec.get('workerProxy'):
        shutil.copy(token_path, os.path.join(sandbox, TOKEN_SANDBOX_NAME))
        os.chmod(os.path.join(sandbox, TOKEN_SANDBOX_NAME), 0o600)

    # The epicprod payload, whole, from the frozen package unless a
    # developer's canary names another: the dispatcher runs
    # sandbox/payload/run.sh. Its version rides on the submission record.
    payload_dir = payload_dir or _payload_dir()
    shutil.copytree(payload_dir, os.path.join(sandbox, "payload"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    spec['payload_version'] = _payload_version(payload_dir)
    _log(f"payload {spec['payload_version'] or '(no VERSION)'} from {payload_dir}")

    with open(os.path.join(workdir, "spec.json"), "w") as f:
        json.dump(spec, f, indent=2)
    return workdir


def _sync_expected_inventory(task_name, spec_path):
    """Best-effort local DB update for expected file inventory.

    This runs only after record-submission succeeds, so the PCS task has the
    JEDI id needed for expected rows. Failure here must not turn a successful
    submission into a failed submission.
    """
    with open(spec_path) as f:
        submitted_spec = json.load(f)
    if submitted_spec.get('event_service'):
        # Closes contain event ranges, not one file per CSV chunk.
        _log('ES coverage uses registered ranges; no fixed row inventory')
        return
    if not os.path.isfile(MANAGE_PY):
        _log(f"WARNING: cannot sync expected inventory; manage.py not found: {MANAGE_PY}")
        return
    cmd = [
        sys.executable, MANAGE_PY, "sync_epicprod_inventory",
        "--prod-task", task_name,
        "--spec-file", spec_path,
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        _log("WARNING: expected inventory sync timed out after 60s")
        return
    for line in (p.stdout or "").splitlines():
        _log(f"  inventory-sync: {line}")
    for line in (p.stderr or "").splitlines():
        _log(f"  inventory-sync: {line}")
    if p.returncode != 0:
        _log(f"WARNING: expected inventory sync failed rc={p.returncode}")


def _load_sibling(name):
    """A sibling script as a module (they have no package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        name.replace('-', '_').replace('.py', ''), os.path.join(HERE, name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _output_lifetime_s(spec, args):
    """The lifetime of a run that has one: a canary's (the dispatcher's
    payload-canary setting) or a trial's; None for production."""
    if args.canary_stamp:
        return int(_load_sibling("evgen_job_dispatcher.py").CANARY_LIFETIME_S)
    if args.trial or spec.get('trial'):
        return int(args.trial_lifetime_days) * 86400
    return None


def _outputs_to_create(spec, args):
    """The datasets this submission's jobs register into. A production or
    trial submission carries them on its spec (PCS composes them with
    their metadata, swf_epicprod.output_datasets); a payload canary
    writes everything into the one flat dataset the dispatcher's
    payload-canary mode names, with no metadata, as the payload does."""
    if args.canary_stamp:
        d = _load_sibling("evgen_job_dispatcher.py")
        return [{'level': 'CANARY', 'dataset': f"/{d.CANARY_DATASET_ROOT}/{args.canary_stamp}",
                 'metadata': None}]
    return list(spec.get('outputs') or [])


def _require_fresh_bnl_namespace(spec):
    """Refuse PanDA output/log collections, including JEDI's generated suffixes."""
    from rucio.client import Client
    from rucio.common.exception import DataIdentifierNotFound
    names = _load_sibling('evgen_dataset_names.py').panda_dataset_names(spec)
    if not names:
        return
    op = _load_sibling('panda-task-operation.py')
    client = Client(rucio_host=op.RUCIO_URL, auth_host=op.RUCIO_URL,
                    account=op.RUCIO_ACCOUNT, auth_type='x509_proxy',
                    creds={'client_proxy': op.X509_PROXY}, ca_cert=None, vo=op.RUCIO_VO)
    for name in names:
        # JEDI's template ends in '/', but its actual dataset has a numeric
        # suffix. The template container need not exist in Rucio at all.
        stem = name.rstrip('/')
        for exact in (name, stem):
            try:
                client.get_did(op.RUCIO_SCOPE, exact)
            except DataIdentifierNotFound:
                continue
            raise RuntimeError(f"BNL Rucio name already used: {op.RUCIO_SCOPE}:{exact}")
        matches = client.list_dids(op.RUCIO_SCOPE, filters={'name': stem + '.*'},
                                   did_type='collection')
        first = next(iter(matches), None)
        if first is not None:
            raise RuntimeError(f"BNL Rucio name already used: {op.RUCIO_SCOPE}:{first}")
    # A log file can outlive its dataset. Its serial LFN would still collide.
    if not spec.get('noLog'):
        matches = client.list_dids(op.RUCIO_SCOPE,
                                   filters={'name': spec['outDS'] + '.*.log.tgz'}, did_type='file')
        first = next(iter(matches), None)
        if first is not None:
            raise RuntimeError(f"BNL Rucio log name already used: {op.RUCIO_SCOPE}:{first}")


# What a dataset's metadata says of how all its files were made.
SAME_IN_EVERY_TRY = ('software_release', 'geometry_config', 'is_background_mixed')


def _refuse_occupied(client, scope, out, did, spec, rse):
    """Raise unless the existing dataset ``did`` is one this rerun may
    register into: PCS sent the rerun into the original datasets (the
    spec's ``rerun``, swf-epicprod docs/EPICPROD_RETRIES.md, Where a rerun
    writes), names this one as the task's own, and the job puts the try in
    the names of this level's files.

    The dataset must also hold what the jobs will write: open, not
    expiring, with a lasting rule at the storage they write to. A rule is
    not added for them here, since it would copy the whole dataset there:
    PCS gives such a rerun FULL and RECO datasets of its own, and this
    catches a rule that changed since.
    And it must describe it: the release, the geometry and the background
    mixing the dataset declares are those of these jobs. A generated sample
    is the same whichever try registers it, so its dataset is kept as it is.
    """
    name = str(out['dataset'])
    rerun = spec.get('rerun') or {}
    own = bool(rerun.get('original_datasets')) and f"{scope}:{name}" in (rerun.get('datasets') or [])
    if not own or out.get('level') not in ('FULL', 'RECO', 'EVGEN'):
        raise RuntimeError(f"JLab Rucio name already used: {scope}:{name}")
    where = f"rerun into {scope}:{name} refused"
    marked = str((spec.get('env') or {}).get('EPICPROD_SWITCH_OUTPUT_TRY') or '')
    if out['level'] != 'EVGEN' and (not marked or marked != str(rerun.get('try'))):
        raise RuntimeError(f"{where}: its file names would not carry try {rerun.get('try')}")
    if str(did.get('type')) != 'DATASET' or not did.get('open'):
        raise RuntimeError(f"{where}: it is not an open dataset")
    if did.get('expired_at'):
        raise RuntimeError(f"{where}: it expires at {did['expired_at']}")
    from swf_epicprod.output_datasets import lasting_storage
    working, idle = lasting_storage(list(client.list_did_rules(scope, name)))
    if rse not in working:
        raise RuntimeError(f"{where}: the jobs write to {rse}, and its lasting rules are at "
                           f"{', '.join(working) or 'no storage'}"
                           + (f"; not in force: {', '.join(idle)}" if idle else ''))
    if out.get('metadata'):
        declared = client.get_metadata(scope, name, plugin='ALL')
        differ = [f"{key} is {declared[key]!r} there and {out['metadata'][key]!r} here"
                  for key in SAME_IN_EVERY_TRY
                  if declared.get(key) is not None and out['metadata'].get(key) is not None
                  and str(declared[key]).lower() != str(out['metadata'][key]).lower()]
        if differ:
            raise RuntimeError(f"{where}: {'; '.join(differ)}. Files of both would share one dataset; "
                               "a different setup is a new edition of the sample")


def _precreate_outputs(spec, args):
    """Refuse occupied namespaces before creating fresh JLab output datasets.

    A rerun into the original datasets of its own task keeps those that
    exist (``_refuse_occupied``) and creates the rest. All metadata and
    both catalogs are checked before the first creation. Catalog errors
    fail closed; existing datasets are never amended here.
    """
    outputs = _outputs_to_create(spec, args)
    if not outputs:
        raise RuntimeError("the spec names no output dataset to create")
    from rucio.common.exception import DataIdentifierNotFound
    from swf_epicprod.payload.register_to_rucio import validate_metadata
    evgen = _load_sibling("register-evgen-rucio.py")
    scope = evgen.RUCIO_SCOPE
    rse = str((spec.get('env') or {}).get('OUT_RSE') or 'EIC-XRD')
    lifetime = _output_lifetime_s(spec, args)
    client = evgen.rucio_client()
    _require_fresh_bnl_namespace(spec)
    kept = set()
    for out in outputs:
        if out.get('metadata'):
            validate_metadata(out['metadata'])
        name = str(out['dataset'])
        try:
            did = client.get_did(scope, name)
        except DataIdentifierNotFound:
            continue
        _refuse_occupied(client, scope, out, did, spec, rse)
        kept.add(name)
    # On the spec from the start: a creation that fails part way leaves the
    # datasets before it, which the attempt's record then names.
    record = spec['output_datasets'] = []
    for out in outputs:
        name = str(out['dataset'])
        if name in kept:
            record.append(dict(dataset=f"{scope}:{name}", level=out.get('level'), rse=rse,
                               created=False, rule='kept', metadata='kept'))
            _log(f"output dataset {scope}:{name}: the task's own, kept with its rule and metadata; "
                 f"files carry try {spec['rerun']['try']}")
            continue
        meta = out.get('metadata') or None
        rule = {'account': client.account, 'copies': 1, 'rse_expression': rse,
                'grouping': 'DATASET', 'lifetime': lifetime}
        try:
            client.add_dataset(scope=scope, name=name, meta=meta, rules=[rule], lifetime=lifetime)
        except Exception as exc:
            raise RuntimeError(f"could not create output dataset {scope}:{name}: {exc}") from exc
        entry = dict(dataset=f"{scope}:{name}", level=out.get('level'), rse=rse,
                     created=True, rule='added', metadata='set' if meta else 'none')
        record.append(entry)
        _log(f"output dataset {entry['dataset']}: created, rule added, "
             f"metadata {entry['metadata']}" + (f", lifetime {lifetime}s" if lifetime else ""))
    return record


def _record_submission_failure(args, reason, spec=None):
    """Record the failed attempt, with the output datasets it had created:
    the next attempt of the task finds them its own."""
    if not args.panda_tasks_id or not args.swf_monitor_url:
        return
    try:
        _api_post_json(
            args.swf_monitor_url,
            "/pcs/api/prod-tasks/record-submission-failure/",
            {"name": args.task_name},
            {"panda_tasks_id": args.panda_tasks_id, "reason": reason,
             "output_datasets": [d for d in (spec or {}).get('output_datasets') or [] if d.get('created')]},
            args.token,
            owner=args.owner,
        )
    except Exception as e:
        _log(f"WARNING: could not record submission failure: {e}")


def main():
    ap = argparse.ArgumentParser(description="Submit a PCS ProdTask to PanDA (client-API EVGEN).")
    ap.add_argument("--task-name", required=True, help="ProdTask.name to submit")
    ap.add_argument("--panda-tasks-id", help="Allocated PCS PandaTasks association id")
    ap.add_argument("--swf-monitor-url",
                    default=os.environ.get("SWF_MONITOR_URL", "").rstrip("/"),
                    help="swf-monitor base URL incl. /swf-monitor app path")
    ap.add_argument("--token",
                    default=os.environ.get("SWFMON_TOKEN") or os.environ.get("SWF_MONITOR_TOKEN", ""),
                    help="DRF token for the record-submission POST")
    ap.add_argument("--owner", default=os.environ.get("SWF_TASK_OWNER", ""),
                    help="ProdTask.created_by; sent as X-Remote-User for the owner-gated record write")
    ap.add_argument("--auth-vo", default=DEFAULT_AUTH_VO,
                    help="PANDA_AUTH_VO for the submission (default EIC.production)")
    ap.add_argument("--pclient-setup", default=DEFAULT_PCLIENT_SETUP,
                    help="panda-client environment setup to source")
    ap.add_argument("--timeout", type=int, default=300,
                    help="seconds before the submission run is abandoned")
    ap.add_argument("--residual", action="store_true",
                    help="residual .tryN: the spec covers only manifest rows "
                         "with no registered RECO output "
                         "(JEDI_INTEGRATION.md § Residual rerun)")
    ap.add_argument("--canary-stamp", default="",
                    help="payload canary: submit manifest row 1 alone under the "
                         "canary account to --canary-queue, outputs to the "
                         "expiring dataset epic:/TEST/canary/<stamp>; nothing "
                         "is recorded on the PCS task (site-canary "
                         "IMPLEMENTATION.md, Payload canaries)")
    ap.add_argument("--canary-priority", type=int, default=CANARY_TASK_PRIORITY,
                    help="the canary's task priority; below the queue's production "
                         "jobs, a test bound to its own pilots is left to them")
    ap.add_argument("--canary-queue", default="",
                    help="the PanDA queue a payload canary is sent to")
    ap.add_argument("--canary-row", type=int, default=0,
                    help="payload canary: this manifest row (1-based) of the "
                         "task's spec instead of row 1")
    ap.add_argument("--canary-row-text", default="",
                    help="payload canary: this exact manifest row "
                         "(file,ext,nevents,ichunk) instead of one of the "
                         "spec's, the crashed job's row of a reproduction "
                         "(swf-epicprod SEGFAULT_DIAGNOSIS.md, Reproduction)")
    ap.add_argument("--canary-defer-datasets", action="store_true",
                    default=os.environ.get("CANARY_DEFER_DATASETS", "") == "1",
                    help="payload canary only: submit without creating the "
                         "expiring /TEST output dataset first, so the payload's "
                         "own handling of a catalog that does not answer can be "
                         "exercised during a JLab Rucio outage (the file is "
                         "preserved at the RSE either way; the registration is "
                         "owed). Never for production: a production task's "
                         "datasets exist at submission (RUCIO_REGISTRATION_"
                         "CONTRACT.md § 2). Also CANARY_DEFER_DATASETS=1")
    ap.add_argument("--canary-container", default="",
                    help="payload canary: run this container image instead "
                         "of the configuration's (a reproduction runs the "
                         "image the crashed task ran)")
    ap.add_argument("--canary-mem-limit-mb", type=int, default=0,
                    help="payload canary: an address-space limit (RLIMIT_AS, "
                         "MB) the dispatcher puts on the payload, so a "
                         "reference run matches the production queue's "
                         "memory")
    ap.add_argument("--es-input-files", default="",
                    help="comma-separated file names of --es-input-dataset that the task takes, "
                         "and no others: an input read where it resides, a catalog's own dataset "
                         "(swf-epicprod evgen_es.catalog_input)")
    ap.add_argument("--es-file-events", default="",
                    help="with --es-input-files: each file's events, NAME=EVENTS comma-separated, "
                         "the task at their sum (JEDI's useRealNumEvents with the counts the ePIC "
                         "DDM interface gives the listing; swf-epicprod production_es file_events)")
    ap.add_argument("--es-input-dataset", default="",
                    help="payload canary as an Event Service job (swf-epicprod "
                         "NODE_EVENT_DISPATCHER.md): this PanDA input dataset "
                         "(the row's EVGEN file, in the PanDA catalog) is what "
                         "JEDI makes ranges over; the dispatcher's es mode "
                         "takes the ranges from the pilot's channel and runs "
                         "each through the payload in the task's image")
    ap.add_argument("--canary-bg-merger", default="",
                    choices=["", "hepmcmerger", "timeframebuilder"],
                    help="payload canary: the background merger the payload "
                         "runs (BG_MERGER; swf-epicprod EPICPROD_PAYLOAD.md, "
                         "Background merging); timeframebuilder is for "
                         "validation only")
    ap.add_argument("--canary-payload-ref", default="",
                    help="payload canary: run the payload of this pull request "
                         "(pr:<N>), branch (<branch>) or fork branch "
                         "(<owner>:<branch>) of swf-epicprod instead of the "
                         "deployed one (swf-epicprod docs/DEVELOPING_THE_PAYLOAD.md)")
    ap.add_argument("--canary-switch", action="append", default=[],
                    help="payload canary: EPICPROD_SWITCH_<NAME>=<value> in the "
                         "job's environment; repeatable")
    ap.add_argument("--canary-credential", choices=["panda", "token"], default="panda",
                    help="payload canary: panda, the job writes and registers with "
                         "the tokens it gets from the PanDA server, as production "
                         "does (default); token also ships the token file of "
                         "--canary-token-file as BEARER_TOKEN_FILE")
    ap.add_argument("--canary-token-file", default=os.environ.get("CANARY_TOKEN_FILE", ""),
                    help="payload canary, token credential: the token file shipped "
                         "(default $CANARY_TOKEN_FILE)")
    ap.add_argument("--canary-threads", type=int, default=0,
                    help="payload canary: cores the job requests and threads "
                         "npsim and eicrecon run with (where the image "
                         "supports it); memory stays per core")
    ap.add_argument("--canary-es-events", type=int, default=0,
                    help="payload canary as an Event Service job in the canary "
                         "queue's production shape: the first N events of the "
                         "task, a feeder's particle-gun sample, on the whole "
                         "node (swf-epicprod production_es.canary; site-canary "
                         "IMPLEMENTATION.md, Payload canaries)")
    ap.add_argument("--es-events-per-range", type=int, default=0,
                    help="Event Service canary: events per range "
                         "(nEventsPerWorker); with --es-input-dataset")
    ap.add_argument("--es-worker-proxy", action="store_true",
                    help="native ES canary: use the pilot's credential on the "
                         "worker instead of uploading a proxy in the sandbox")
    ap.add_argument("--es-events", type=int, default=0,
                    help="Event Service canary: events of the input file the "
                         "job covers (nEventsPerJob and nEventsPerInputFile); "
                         "with --es-input-dataset")
    ap.add_argument("--canary-out-rse", default="",
                    help="payload canary: register its outputs at this RSE "
                         "instead of the configuration's (a test at JLab's "
                         "EIC-XRD while the production RSE is down, or a test "
                         "RSE); the canary dataset is created there too")
    ap.add_argument("--canary-jlab-unreachable", action="store_true",
                    help="TEST ONLY, payload canary: the JLab catalog is made "
                         "unreachable to the job's registration (payload "
                         "test_jlab_unreachable.sh), so its outputs take the "
                         "failover paths: preserved and pending at BNL-XRD, or "
                         "stashed there from another --canary-out-rse")
    ap.add_argument("--es-direct-input", action="store_true",
                    help="Event Service canary: the pilot hands the input as a "
                         "TURL instead of copying it (its --accessmode=direct, "
                         "read as a substring of the job parameters, so it rides "
                         "inside the exec where runGen never sees it), and "
                         "runGen takes the input as given (--givenPFN); for a "
                         "queue that cannot reach the input's storage (npps0)")
    ap.add_argument("--es-fine-grained", action="store_true",
                    help="Event Service canary as fine-grained processing "
                         "(the server's no-merge flavor): every event a "
                         "range, finished ranges counted at the job's end, "
                         "the rest back to the file; --es-events-per-range "
                         "is then the harness's unit, consecutive events "
                         "run as one chunk")
    ap.add_argument("--es-fine-range-events", type=int, default=1,
                    help="with --es-fine-grained: events per range "
                         "(JEDI's nEventsPerFineGrainedRange, split rule FR); "
                         "one by default; must divide --es-events-per-range, "
                         "the harness's unit")
    ap.add_argument("--es-quantum-s", type=int, default=0,
                    help="Event Service canary: the loss quantum in seconds; "
                         "the harness's unit is this over the configuration's "
                         "measured seconds per event on the queue (the "
                         "monitor's /api/panda/seconds-per-event/, the finished "
                         "production jobs of the task's name over 14 days), in "
                         "place of --es-events-per-range; no measurement, no "
                         "submission")
    ap.add_argument("--es-measure-queue", default="",
                    help="Event Service canary: the queue whose record measures "
                         "the seconds per event for --es-quantum-s, when the "
                         "canary queue has no production of its own (the "
                         "Perlmutter test queue runs the production queue's nodes)")
    ap.add_argument("--es-close-s", type=int, default=0,
                    help="Event Service canary: seconds between the harness's "
                         "closes, each the units since the last merged into one "
                         "podio file and registered (payload es/es_close.sh); "
                         "0 = each unit registers its own file")
    ap.add_argument("--es-max-attempt", type=int, default=1,
                    help="Event Service canary: job attempts over the input "
                         "file (default 1, a canary's); 2 or more lets a job "
                         "that ended with units untaken (the deadline drain) "
                         "be followed by the next job over what is left")
    ap.add_argument("--es-max-failure", type=int, default=0,
                    help="Event Service canary: passes over the input file that "
                         "credit nothing (a failed job) before the file is given "
                         "up (JEDI maxFailure); 0 = unset. A pass that credits "
                         "ranges ends fg_partial, counts against --es-max-attempt "
                         "only, so on a preemptible queue set --es-max-attempt "
                         "high and bound the passes without progress here")
    ap.add_argument("--es-preempt-at-s", type=int, default=0,
                    help="TEST AND DEMO ONLY: the harness ends suddenly at this many "
                         "seconds, as a preempted node does, and records the processing "
                         "cut off and the output never shipped")
    ap.add_argument("--es-ram-per-core-mb", type=int, default=0,
                    help="Event Service canary: memory per core (MBPerCoreFixed); "
                         "on a whole-node queue the job asks for this times the "
                         "node's cores, which must fit the node")
    ap.add_argument("--es-slots", default="auto",
                    help="Event Service canary: the node harness's slots, one "
                         "resident EICrecon and one range at a time each. "
                         "'auto' (default) takes them from the node the job "
                         "lands on (evgen_job_dispatcher.es_slot_count) and "
                         "the job declares one core; a number fixes both")
    ap.add_argument("--es-deadline-s", type=int, default=0,
                    help="Event Service canary: seconds of wall after which the "
                         "harness takes no further range and drains (0 = none)")
    ap.add_argument("--es-margin-s", type=int, default=1800,
                    help="Event Service canary: the margin before the deadline "
                         "at which taking ranges stops (default 1800)")
    ap.add_argument("--trial", action="store_true",
                    help="trial run (docs/PCS.md, Trials): the composed "
                         "configuration submitted small and for real — one "
                         "job, --trial-events events, outputs under "
                         "epic:/TEST/<root> in the production layout with a "
                         "lifetime. Unlike a canary it keeps the production "
                         "processing type and owner: a trial is a production "
                         "task in everything but scale and destination.")
    ap.add_argument("--trial-events", type=int, default=100,
                    help="events per job in a trial run (default 100)")
    ap.add_argument("--trial-root", default="TEST/trial",
                    help="Rucio root for trial outputs (default TEST/trial)")
    ap.add_argument("--trial-lifetime-days", type=int, default=14,
                    help="lifetime on everything a trial registers")
    ap.add_argument("--trial-queue", default="",
                    help="the PanDA queue a trial is sent to")
    args = ap.parse_args()
    if args.es_worker_proxy and (not args.canary_stamp or not args.es_input_dataset):
        _log('ERROR: --es-worker-proxy requires an Event Service canary')
        return 2
    if bool(args.canary_stamp) != bool(args.canary_queue):
        _log("ERROR: --canary-stamp and --canary-queue go together")
        return 2
    if args.canary_defer_datasets and not args.canary_stamp:
        _log("ERROR: --canary-defer-datasets is for payload canaries only")
        return 2
    if args.canary_es_events and (not args.canary_stamp or args.es_input_dataset
                                  or args.canary_row or args.canary_row_text
                                  or args.canary_threads or args.canary_mem_limit_mb):
        _log("ERROR: --canary-es-events is a payload canary of its own: no "
             "--es-input-dataset, row, thread or memory-limit settings")
        return 2
    # A developer's canary (swf-epicprod docs/DEVELOPING_THE_PAYLOAD.md):
    # its settings are checked before anything is fetched or submitted.
    developer = bool(args.canary_payload_ref or args.canary_switch
                     or args.canary_credential != "panda")
    if developer and not args.canary_stamp:
        _log("ERROR: --canary-payload-ref, --canary-switch and --canary-credential "
             "are for payload canaries only")
        return 2
    if args.canary_payload_ref and not PAYLOAD_REF_RE.match(args.canary_payload_ref):
        _log(f"ERROR: payload source {args.canary_payload_ref!r} is not pr:<N>, "
             f"<branch> or <owner>:<branch>")
        return 2
    for switch in args.canary_switch:
        if not PAYLOAD_SWITCH_RE.match(switch):
            _log(f"ERROR: switch {switch!r} is not EPICPROD_SWITCH_<NAME>=<value> "
                 f"(value without spaces or shell characters)")
            return 2
    token_path = None
    if args.canary_credential == "token":
        token_path = args.canary_token_file
        if not token_path or not os.path.isfile(token_path):
            _log("ERROR: a token-only canary needs a token file, and none is configured "
                 "(CANARY_TOKEN_FILE)")
            return 2

    if not args.swf_monitor_url:
        _log("ERROR: no --swf-monitor-url / SWF_MONITOR_URL")
        return 2

    # 1. Fetch the EVGEN spec from PCS (single source of truth).
    spec_query = {"name": args.task_name, "fmt": "evgen"}
    if args.panda_tasks_id:
        spec_query["panda_tasks_id"] = args.panda_tasks_id
    if args.residual:
        spec_query["residual"] = "1"
    if args.canary_row_text:
        # A reproduction brings its row: the spec builder then needs no
        # EVGEN input resolution and no per-job count.
        spec_query["row"] = args.canary_row_text.strip()
    if args.canary_container:
        spec_query["container"] = args.canary_container.strip()
    if args.canary_es_events:
        # PCS builds the spec in the queue's production shape now, over the
        # sample's plan (swf-epicprod production_es.canary_settings).
        spec_query.update(es_canary_queue=args.canary_queue,
                          es_canary_events=int(args.canary_es_events))
    try:
        raw = _api_get(args.swf_monitor_url, "/pcs/api/prod-tasks/command/",
                       spec_query, args.token)
    except Exception as e:
        _log(f"ERROR: could not fetch EVGEN spec for '{args.task_name}': {e}")
        _record_submission_failure(args, f"could not fetch EVGEN spec: {e}")
        return 3
    try:
        spec = json.loads(raw)
    except ValueError:
        _log(f"ERROR: spec endpoint did not return JSON:\n{raw[:500]}")
        _record_submission_failure(args, "spec endpoint did not return JSON")
        return 3
    if not spec.get('outDS') or not spec.get('csvRows'):
        _log(f"ERROR: incomplete EVGEN spec for '{args.task_name}': {raw[:500]}")
        _record_submission_failure(args, "incomplete EVGEN spec")
        return 3
    if args.owner and not spec.get('userName'):
        spec['userName'] = args.owner
    if args.canary_stamp:
        # Payload canary: the configuration's first manifest row through the
        # production payload, as a canary task (canary user, processing type
        # canary, one job, one attempt) on the named queue, its outputs in
        # the expiring dataset the dispatcher's payload-canary mode names.
        qtag = args.canary_queue.lower()
        rows = list(spec['csvRows'])
        if args.canary_row_text:
            # A reproduction runs the crashed job's own row: the sandbox
            # manifest holds that row alone, and the dispatcher's row 1
            # is it.
            spec['csvRows'] = [args.canary_row_text.strip()]
        elif args.canary_row:
            if args.canary_row < 1 or args.canary_row > len(rows):
                _log(f"ERROR: --canary-row {args.canary_row} is outside the "
                     f"spec's {len(rows)} rows")
                return 2
            spec['csvRows'] = [rows[args.canary_row - 1]]
        else:
            spec['csvRows'] = rows[:1]
        spec['outDS'] = f"group.EIC.canary.{qtag}.{args.canary_stamp}"
        if args.canary_es_events:
            # The production Event Service job on the whole node: the
            # dispatcher's es mode with the harness settings production
            # carries, its closes registered into the expiring canary dataset.
            from swf_epicprod.production_es import canary as es_canary
            try:
                es_canary(spec, args.canary_stamp)
            except ValueError as e:
                _log(f"ERROR: {e}")
                return 2
            _log(f"event service canary: {args.canary_es_events} events in the "
                 f"production shape of {args.canary_queue}, {spec.get('nCore')} cores")
        else:
            if args.canary_threads > 0:
                spec['nCore'] = int(args.canary_threads)
                _log(f"canary threads: {spec['nCore']} cores requested, "
                     f"{spec.get('memory', 4096)} MB per core")
            # Settings ride as an environment prefix on the dispatcher command,
            # as a trial's do.
            prefix = (f"CANARY_MEM_LIMIT_MB={int(args.canary_mem_limit_mb)} "
                      if args.canary_mem_limit_mb else "")
            spec['exec'] = (f"{prefix}python3 evgen_job_dispatcher.py payload-canary "
                            f"{spec['csvBase']} {args.canary_stamp}")
        # Above the production band: a canary is one job whose point is a
        # prompt verdict. At its PCS task's priority it waited behind every
        # older production job of the same priority on the queue (2,875 at
        # 900 on BNL_OSG_PanDA_1, 2026-10-24: about 16 hours), and the
        # queue's scheduled canary went stale with it.
        spec.update(site=args.canary_queue, processingType='canary',
                    prodSourceLabel='test', userName='canary', nJobs=1,
                    maxAttempt=1, skipScout=True, taskPriority=args.canary_priority)
        if args.canary_out_rse:
            spec['env'] = dict(spec.get('env') or {}, OUT_RSE=args.canary_out_rse)
            _log(f"canary outputs to {args.canary_out_rse}")
        if args.canary_bg_merger:
            spec['env'] = dict(spec.get('env') or {}, BG_MERGER=args.canary_bg_merger)
            _log(f"canary background merger: {args.canary_bg_merger}")
        if args.canary_jlab_unreachable:
            spec['env'] = dict(spec.get('env') or {}, EPICPROD_TEST_JLAB_UNREACHABLE='1')
            _log("canary TEST: JLab catalog unreachable at registration")
        if args.es_input_dataset:
            # An Event Service canary: JEDI makes ranges of
            # --es-events-per-range over the input dataset's file; the
            # pilot's generic executor hands them to the dispatcher's es
            # mode, which names the channel on its command line (the
            # token the pilot matches to export it) and runs each range
            # through the payload in the task's image, outside the
            # pilot's own container start (evgen_job_dispatcher.py).
            if args.es_quantum_s > 0:
                # The unit from the record: the quantum over the measured
                # seconds per event of this configuration on the queue.
                if not args.es_fine_grained:
                    _log("ERROR: --es-quantum-s sizes a fine-grained task's unit; add --es-fine-grained")
                    return 2
                try:
                    m = json.loads(_api_get(args.swf_monitor_url, "/api/panda/seconds-per-event/",
                                            {"task": args.task_name,
                                             "queue": args.es_measure_queue or args.canary_queue},
                                            args.token))
                except Exception as e:                                   # noqa: BLE001
                    _log(f"ERROR: seconds per event not read: {e}")
                    return 2
                if not m.get("s_per_event"):
                    _log(f"ERROR: no measured seconds per event for {args.task_name} on "
                         f"{args.es_measure_queue or args.canary_queue} ({m.get('jobs', 0)} finished "
                         f"jobs in {m.get('days')} days)")
                    return 2
                # Whole ranges a unit: a multiple of --es-fine-range-events.
                k = max(1, args.es_fine_range_events)
                args.es_events_per_range = k * max(1, int(round(args.es_quantum_s / float(m["s_per_event"]) / k)))
                _log(f"unit: {args.es_events_per_range} events = {args.es_quantum_s} s over "
                     f"{m['s_per_event']} s/event ({m['jobs']} finished jobs of the configuration on "
                     f"{m['queue']}, median {m['median_wall_s']} s for {m['median_events']} events)")
            if (args.es_events_per_range < 1 and not args.es_fine_grained) or args.es_events < 1:
                _log("ERROR: --es-input-dataset needs --es-events-per-range "
                     "(or --es-fine-grained) and --es-events")
                return 2
            if args.es_fine_range_events != 1 and (
                    not args.es_fine_grained or args.es_fine_range_events < 1
                    or args.es_events_per_range < 1
                    or args.es_events_per_range % args.es_fine_range_events):
                _log("ERROR: --es-fine-range-events needs --es-fine-grained and "
                     "must divide --es-events-per-range")
                return 2
            deadline = (f"ES_DEADLINE_S={int(args.es_deadline_s)} ES_MARGIN_S={int(args.es_margin_s)} "
                        if args.es_deadline_s else "")
            # A fine-grained task's ranges hold --es-fine-range-events events
            # (one by default); the harness runs --es-events-per-range events
            # of them as one unit (the loss quantum, the chunk that names the
            # outputs). Ranges above one event need a batch-channel pilot,
            # which counts events; the stock pilot counts ranges.
            per_unit = (f"ES_EVENTS_PER_UNIT={int(args.es_events_per_range)} "
                        if args.es_fine_grained and args.es_events_per_range > 0 else "")
            close = f"ES_CLOSE_S={int(args.es_close_s)} " if args.es_close_s > 0 else ""
            # TEST AND DEMO ONLY: a sudden end (swf-epicprod es_harness.py
            # --preempt-at-s). Never set on production submissions.
            if args.es_preempt_at_s > 0:
                close += f"ES_PREEMPT_AT_S={int(args.es_preempt_at_s)} "
                _log(f"ES PREEMPT (test/demo): sudden end at {int(args.es_preempt_at_s)} s")
            es_slots = str(args.es_slots).strip().lower()
            if es_slots != 'auto' and not es_slots.isdigit():
                _log(f"ERROR: --es-slots is 'auto' or a number, not {args.es_slots!r}")
                return 2
            spec['exec'] = (f"ES_PAYLOAD_IMAGE={spec.get('containerImage', '')} "
                            f"ES_SLOTS={es_slots} {deadline}{per_unit}{close}"
                            f"python3 evgen_job_dispatcher.py es "
                            f"{spec['csvBase']} {args.canary_stamp} "
                            f"$PILOT_EVENTRANGECHANNEL"
                            + (" --accessmode=direct" if args.es_direct_input else ""))
            if args.es_worker_proxy:
                if args.canary_credential != 'panda':
                    _log('ERROR: --es-worker-proxy requires the panda canary credential')
                    return 2
                spec['workerProxy'] = True
                spec['exec'] = 'ES_WORKER_PROXY=1 ' + spec['exec']
            spec['nCore'] = 1 if es_slots == 'auto' else int(es_slots)
            if args.es_ram_per_core_mb > 0:
                # The memory is per core, and a queue that declares a whole
                # node's cores (NERSC_Perlmutter_epic_es: 256) multiplies it:
                # 3.7 GB x 256 = 922 GB, more than a node holds, and no pilot
                # could take the job (task 40225).
                spec['memory'] = int(args.es_ram_per_core_mb)
                _log(f"event service memory: {spec['memory']} MB per core")
            if args.es_max_attempt > 1:
                spec['maxAttempt'] = int(args.es_max_attempt)
            if args.es_max_failure > 0:
                spec['maxFailure'] = int(args.es_max_failure)
            if args.es_direct_input:
                # runGen takes the input as given (the kernel's --givenPFN)
                spec['directInput'] = True
            if args.es_input_files:
                spec['inputFiles'] = [n for n in args.es_input_files.split(',') if n]
            file_events = {}
            for pair in [p for p in args.es_file_events.split(',') if p]:
                name, _, count = pair.partition('=')
                file_events[name] = int(count)
            spec.update(inputDataset=args.es_input_dataset, nFilesPerJob=1,
                        nEventsPerInputFile=int(args.es_events),
                        nEventsPerJob=int(args.es_events),
                        nEventsPerWorker=int(args.es_events_per_range),
                        fineGrainedProc=bool(args.es_fine_grained),
                        fineGrainedRangeEvents=int(args.es_fine_range_events),
                        # The es_events storage's record reaches the pilot
                        # from the queue's published ddmendpoints.json
                        # (perlmutter/<queue>/, STORAGEDATA_SERVER_URL in
                        # the launcher), not from the job: the pilot's
                        # executor resolves the storage id on the
                        # pilot-wide information service, which a job-level
                        # record does not reach (job 3494150).
                        # The job keeps its log dataset: an Event Service
                        # job's pilot log is its only full account (the
                        # worker record carries selected lines). The site
                        # pilot of September made the ES log tarball from
                        # the wrong directory (3494150, pilot error 1165);
                        # the native pilot is tested on its own.
                        )
            if file_events:
                if list(file_events) != spec.get('inputFiles'):
                    _log('ERROR: --es-file-events must name the --es-input-files, in order')
                    return 2
                spec.pop('nEventsPerInputFile', None)
                spec.update(epicFileEvents=file_events, nEventsPerJob=sum(file_events.values()),
                            nEvents=sum(file_events.values()), nJobs=len(file_events))
            _log(f"event service canary: {args.es_events} events of "
                 f"{args.es_input_dataset} in ranges of "
                 + (f"{args.es_fine_range_events} (fine-grained), units of {args.es_events_per_range or 1}"
                    if args.es_fine_grained else str(args.es_events_per_range)))
        _log(f"payload canary {spec['outDS']} on {args.canary_queue}: "
             f"row {spec['csvRows'][0]}"
             + (f", RLIMIT_AS {args.canary_mem_limit_mb} MB"
                if args.canary_mem_limit_mb else ""))
    elif args.trial or spec.get('trial'):
        # The spec carries the trial's own settings when the task is a
        # trial, so submitting one needs no flag; --trial with explicit
        # options remains for a submission driven from the command line.
        t = spec.get('trial') or {}
        if not t:
            spec['trial'] = {'events': int(args.trial_events),
                             'outputRoot': args.trial_root}
        if t:
            args.trial_events = int(t.get('events') or args.trial_events)
            args.trial_root = str(t.get('outputRoot') or args.trial_root)
            args.trial_lifetime_days = int(
                t.get('lifetimeDays') or args.trial_lifetime_days)
            args.trial_queue = args.trial_queue or str(t.get('site') or '')
        # Trial: the composed configuration run small and for real. One
        # manifest row, a hundred events of it, outputs under
        # epic:/TEST/<root> in the production layout with a lifetime —
        # the settings ride as an environment prefix on the dispatcher
        # command, which passes them through to the payload. The
        # processing type and owner stay production's, because that is
        # what a trial proves; only PCS knows it is a trial, from the
        # suffix in its name (docs/PCS.md, Trials).
        lifetime_s = int(args.trial_lifetime_days) * 86400
        if spec.get('event_service'):
            # An Event Service trial is already one job of the task's shape
            # at the trial's events, its RECO under the trial root with the
            # lifetime (swf_epicprod.production_es.trial_settings and apply).
            # PCS builds it so, and the spec then carries its trial settings;
            # --trial cannot bound a production Event Service spec.
            if not t:
                _log('ERROR: an Event Service trial is composed in PCS (its spec '
                     'carries the trial settings); --trial does not bound a '
                     'production Event Service spec')
                return 2
            spec['skipScout'] = True
        elif int(t.get('jobs') or 1) > 1 and len(spec['csvRows']) > 1:
            # A trial larger than one job runs as a task: PCS chose the
            # manifest rows that hold its events, each row one job at its
            # own count, the last cut to the remainder (swf-epicprod
            # pcs.commands.trial_rows), so the dispatcher is given no
            # TRIAL_EVENTS to override them with. Its jobs retry as
            # production's do (docs/PCS.md, Trials).
            spec['exec'] = (
                f"TRIAL_OUTPUT_ROOT={args.trial_root} "
                f"TRIAL_LIFETIME_S={lifetime_s} "
                f"python3 evgen_job_dispatcher.py %RNDM=0 {spec['csvBase']}"
            )
            spec.update(nJobs=len(spec['csvRows']), skipScout=True)
        else:
            spec['csvRows'] = list(spec['csvRows'])[:1]
            spec['exec'] = (
                f"TRIAL_OUTPUT_ROOT={args.trial_root} "
                f"TRIAL_LIFETIME_S={lifetime_s} "
                f"TRIAL_EVENTS={int(args.trial_events)} "
                # %RNDM=0 is the token JEDI substitutes when it makes job
                # parameters, and is what the production exec uses; a shell
                # ${SEQNUMBER} is not resolved and job generation crashes.
                f"python3 evgen_job_dispatcher.py %RNDM=0 {spec['csvBase']}"
            )
            spec.update(nJobs=1, maxAttempt=1, skipScout=True)
        if args.trial_queue:
            spec['site'] = args.trial_queue
        _log(f"trial {spec['outDS']} on {spec.get('site') or '(brokered)'}: "
             f"{args.trial_events} events"
             + (f" in {spec['nJobs']} jobs" if int(spec.get('nJobs') or 1) > 1 else "")
             + (" (Event Service)" if spec.get('event_service') else "")
             + f", outputs under epic:/{args.trial_root}, lifetime {args.trial_lifetime_days}d")
    # Recheck the final destination in the credentialed doer: a request
    # queued before retirement, a trial or a payload canary bypasses the
    # current PCS admission check. This creates tasks, never existing jobs.
    from swf_epicprod.regulation import require_task_destination
    try:
        require_task_destination(spec.get('site'))
        _check_destination_image(args, spec)
    except Exception as exc:
        _log(f"ERROR: {exc}")
        _record_submission_failure(args, str(exc))
        return 2
    if spec.get('site') in OBJECT_STORE_LOG_QUEUES:
        # The kernel drops the log dataset on noLog (evgen_panda_submit.py).
        spec['noLog'] = True
        _log(f"site {spec['site']}: no log dataset (object-store log stage-out)")
    node_cores = WHOLE_NODE_CANARY_QUEUES.get(spec.get('site'))
    threads = max(1, int(spec.get('nCore') or 1))
    if args.canary_stamp and node_cores and node_cores > threads and 'nEventsPerWorker' not in spec:
        # The whole node, with the job's memory request and the payload's
        # threads unchanged: memory is per core (MBPerCoreFixed), so the
        # per-core figure falls as the cores rise.
        memory = int(spec.get('memory', 4096))
        spec.update(payload_threads=threads, nCore=node_cores,
                    memory=-(-memory * threads // node_cores))
        _log(f"site {spec['site']}: canary asks for the node's {node_cores} cores "
             f"(work-directory allowance), {spec['memory']} MB per core, "
             f"payload threads {threads}")
    _log(f"EVGEN spec for {args.task_name}: outDS={spec['outDS']} "
         f"nJobs={spec.get('nJobs')} skipScout={spec.get('skipScout')}")

    # A developer's canary: its switches ride in the job's environment, its
    # payload is fetched before anything is created, and the source, the
    # commit and the credential ride on the submission record.
    payload_override = None
    if developer:
        if args.canary_switch:
            spec['env'] = dict(spec.get('env') or {},
                               **dict(s.split('=', 1) for s in args.canary_switch))
            _log(f"canary switches: {', '.join(args.canary_switch)}")
        if args.canary_payload_ref:
            try:
                os.makedirs(SUBMIT_TMP_ROOT, exist_ok=True)
                payload_override, commit = _payload_from_ref(
                    args.canary_payload_ref,
                    tempfile.mkdtemp(prefix="payload-ref.", dir=SUBMIT_TMP_ROOT))
            except Exception as e:                                # noqa: BLE001
                _log(f"ERROR: payload source {args.canary_payload_ref}: {e}")
                _record_submission_failure(args, f"payload source {args.canary_payload_ref}: {e}")
                return 3
            spec['payload_ref'], spec['payload_commit'] = args.canary_payload_ref, commit
            # The canary CLI reads this line onto the run.
            _log(f"payload commit: {commit} ({args.canary_payload_ref})")
        spec['canary_credential'] = args.canary_credential
        spec['canary_switches'] = list(args.canary_switch)
        _log(f"canary credential: {args.canary_credential}")

    # 2. The output datasets exist before the task does: created with
    # their rule and metadata under the production account, so the jobs
    # register files into them and carry no dataset-level work
    # (swf-epicprod docs/RUCIO_REGISTRATION_CONTRACT.md § 2).
    if args.canary_defer_datasets:
        # A canary during a catalog outage: its /TEST dataset is not
        # created here, so the submission needs no catalog, and the job
        # meets the outage itself after preserving its output.
        spec['output_datasets'] = [
            {'dataset': f"{_load_sibling('register-evgen-rucio.py').RUCIO_SCOPE}:{o['dataset']}",
             'level': o.get('level'), 'deferred': True,
             'reason': 'canary submitted without dataset creation (--canary-defer-datasets)'}
            for o in _outputs_to_create(spec, args)]
        _log("output datasets deferred: canary submitted without creating them")
    else:
        try:
            spec['output_datasets'] = _precreate_outputs(spec, args)
        except Exception as e:                                    # noqa: BLE001
            _log(f"ERROR: output datasets not created: {e}")
            _record_submission_failure(args, f"output datasets not created: {e}", spec)
            return 8

    # 3. Assemble the sandbox.
    try:
        workdir = _assemble_sandbox(spec, SUBMIT_TMP_ROOT,
                                    payload_dir=payload_override, token_path=token_path)
    except Exception as e:
        _log(f"ERROR: could not assemble sandbox: {e}")
        _record_submission_failure(args, f"could not assemble sandbox: {e}", spec)
        return 3
    _log(f"sandbox: {workdir}")

    # 4. Run the kernel under the panda-client environment (cached OIDC token).
    runner = os.path.join(workdir, "run-submit.sh")
    with open(runner, "w") as f:
        f.write("#!/bin/bash\nset -e\n")
        f.write(f"source {args.pclient_setup}\n")
        f.write(f"export PANDA_AUTH_VO={args.auth_vo}\n")
        f.write(f"python3 {KERNEL_SCRIPT} --spec spec.json --workdir sandbox\n")
    try:
        p = subprocess.run(["bash", runner], cwd=workdir, capture_output=True,
                           text=True, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        _log(f"ERROR: submission timed out after {args.timeout}s")
        _record_submission_failure(args, f"submission timed out after {args.timeout}s", spec)
        return 4
    out = (p.stdout or "") + (p.stderr or "")
    for line in out.splitlines():
        _log(f"  evgen-submit: {line}")
    if p.returncode != 0:
        _log(f"ERROR: kernel exited rc={p.returncode}")
        _record_submission_failure(args, f"kernel exited rc={p.returncode}", spec)
        return 5

    # 5. Parse the JEDI task ID.
    m = JEDITASKID_RE.search(out)
    if not m:
        _log("ERROR: submission succeeded but no jediTaskID in output")
        _record_submission_failure(args, "submission succeeded but no jediTaskID in output", spec)
        return 6
    jedi_task_id = int(m.group(1))
    _log(f"SUBMITTED {args.task_name} -> jediTaskID={jedi_task_id}")
    if args.canary_stamp:
        # A canary task is the canary's record, not the PCS task's: the
        # caller (canary payload-canary) keeps it on the probe run.
        print(f"jediTaskID={jedi_task_id}")
        return 0

    # 6. Record the outcome back to PCS (idempotent; retry a transient failure).
    last_err = None
    for attempt in range(1, RECORD_ATTEMPTS + 1):
        try:
            body = {"jedi_task_id": jedi_task_id}
            if args.panda_tasks_id:
                body["panda_tasks_id"] = args.panda_tasks_id
            if spec.get("outDS"):
                body["panda_task_name"] = spec["outDS"]
            if spec.get("residual"):
                body["residual"] = spec["residual"]
            if spec.get("payload_version"):
                body["payload_version"] = spec["payload_version"]
            if spec.get("output_datasets"):
                # The datasets created for this submission: the explicit
                # Rucio reference of its outputs, written at submission.
                body["output_datasets"] = spec["output_datasets"]
            if spec.get("replaces"):
                body["replaces"] = _replaces_summary(spec)
            if spec.get("rerun"):
                body["rerun"] = spec["rerun"]
            if spec.get("csvRows"):
                # The rows this attempt runs, recorded compactly on the
                # PandaTasks row (pcs/manifests.py): what a later residual
                # of this attempt is computed over.
                body["manifest_rows"] = spec["csvRows"]
            _api_post_json(args.swf_monitor_url, "/pcs/api/prod-tasks/record-submission/",
                           {"name": args.task_name}, body,
                           args.token, owner=args.owner)
            _log(f"recorded jediTaskID={jedi_task_id} on ProdTask {args.task_name}")
            _sync_expected_inventory(args.task_name, os.path.join(workdir, "spec.json"))
            print(jedi_task_id)
            return 0
        except Exception as e:
            last_err = e
            _log(f"record-submission POST attempt {attempt}/{RECORD_ATTEMPTS} failed: {e}")
            if attempt < RECORD_ATTEMPTS:
                time.sleep(RECORD_BACKOFF * attempt)
    _log(f"WARNING: submitted (jediTaskID={jedi_task_id}) but record-submission "
         f"POST failed after {RECORD_ATTEMPTS} attempts: {last_err}")
    print(jedi_task_id)
    return 7


if __name__ == "__main__":
    sys.exit(main())
