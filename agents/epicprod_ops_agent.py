#!/usr/bin/env python3
"""
ePIC production operations agent.

An always-on agent built on the shared testbed agent infrastructure
(`swf_common_lib.base_agent.BaseAgent`) that performs the credentialed
production-operations actions the web tier structurally cannot: it runs as
`wenauseic`, so it holds the Rucio proxy and can drive xrootd.

It is event-driven, not polled. Requests arrive as JSON messages on an anycast
control queue (handled once by the single consumer). Each action is a
`msg_type` dispatched to a `_handle_<msg_type>` method, so growing the agent =
adding a handler. The actual work is delegated to standalone scripts (the
"doers"), keeping each capability usable on its own and the agent a thin,
testbed-native event front end. Long-running doers (fetch, submit) run on
BaseAgent's worker pool via ``run_in_background`` so the single receiver thread
is never blocked; control messages (health_ping, shutdown) act inline.

This is a system-level singleton (not a per-user testbed agent). It runs under a
fixed 'prodops' namespace (from prodops.toml) so it is identifiable in the
monitor and every caller addresses it explicitly, and is managed by systemd like
the swf-*-bot units. The cleaner-killer cron reaps stale/duplicate instances and
keeps one alive.

Capabilities:
  fetch_payload_log  — retrieve + cache one PanDA job's payload log
                       (delegates to scripts/cache-payload-log.py).
  submit_task        — submit one PCS ProdTask to PanDA via prun, reusing the
                       cached production token (delegates to
                       scripts/submit-prod-task.py).
  rucio_snapshot_update — refresh the JLab Rucio output snapshot for the current
                       (+last) campaign and rematch produced datasets onto each
                       task's overrides['outputs'] (delegates to
                       scripts/rucio-snapshot-update.py).
  evgen_rucio_update — assimilate the JLab Rucio EVGEN inventory (epic:/EVGEN/*)
                       and resolve each PCS evgen Dataset onto metadata['rucio']
                       (delegates to scripts/import_evgen_rucio.py --apply).
  evgen_register     — register one EVGEN input directory in JLab Rucio as
                       eicprod (delegates to scripts/register-evgen-rucio.py),
                       then re-assimilate the inventory so it shows matched.
  campaign_progress_refresh — rebuild current campaign progress data and its
                       rendered progress table cache.
  assessment_completed — enforce and register a finished campaign-assessment
                       run (corun callback → validation, floor, registration;
                       swf-epicprod docs/EPICPROD_ASSESSMENTS_V1.md).
  panda_task_operation — run a PanDA-native operation on an existing JEDI task:
                       pause/resume, increase attempts, or retry failed work.
  panda_task_operations — run one paced bulk pause/resume request.
  rse_deletion       — preview, or remove, the datasets matching a pattern on
                       a disk RSE where tape holds a complete copy
                       (swf-epicprod docs/STORAGE.md, Removing datasets).
  panda_sandbox_keepalive — touch the sandbox tarballs of retryable tasks in
                       the PanDA server cache so the 7-day purge passes them
                       by (nightly catalog_sync chain step).
  stash_drain        — catalogue what jobs stashed at BNL when JLab would not
                       take their output, and bring it home when JLab answers
                       (hourly; docs/RUCIO_FAILOVER_STASH.md).
  content_validate   — reconcile each sample's dataset against the production
                       record and store the finding; proposes, never acts
                       (docs/EPICPROD_VALIDATION.md).
  content_accept     — the operator's acceptance of one dataset's content:
                       detach what does not belong, affirm the record, count
                       the recorded events (docs/EPICPROD_VALIDATION.md).
  node_measure_ingest — fold every finished job's per-stage measures into
                       the node measurement store, behind a cursor (hourly;
                       site-canary docs/MEASUREMENTS.md).
  harvester_stdout_capture — copy the harvester's stdout of every failed
                       job at a cache-stdout queue (BNL_ePIC_GOOGLE) into
                       our store before the PanDA cache's seven-day purge;
                       finished jobs behind a switch (hourly;
                       docs/EPICPROD_OPS.md, Harvester stdout records).
  worker_record_capture — copy the harvester worker records of the NERSC
                       queues into our store before PanDA's three-month
                       window drops them (nightly; docs/EPICPROD_OPS.md,
                       Harvester worker records).
  node_guard_cycle   — one cycle of the node guard: the window's terminal
                       production jobs per queue and host judged for black
                       holes, recorded as node_guard_decision; shadow mode
                       acts on nothing (five-minutely; site-canary
                       docs/NODE_GUARD.md).
  es_closeout_cycle  — one cycle of the preemption close-out: a running
                       Event Service job at a listed queue whose shipped
                       record has gone quiet is credited and finished
                       (five-minutely; swf-epicprod swf_epicprod/es_closeout.py,
                       docs/NODE_EVENT_DISPATCHER.md, Preemption).
  dataset_check      — the output datasets of ended tasks against the jobs
                       the tasks were submitted to run: missing, doubled,
                       without a file (hourly; swf-epicprod
                       pcs/dataset_check.py, docs/EPICPROD_VALIDATION.md).
  cric_declared_state — the declared record from CRIC: the PanDA queue
                       status rules, the DDM endpoint status rules and the
                       downtime windows of the EIC queues, endpoints and
                       sites, kept in the entry store with their standing
                       (ten-minutely; swf-epicprod
                       docs/CONTINUOUS_PRODUCTION.md, Declared downtime).
  dataset_definitions_sweep — the definitions sweep on demand: pull the
                       simulation_campaign_datasets clone, then the same
                       sweep the nightly chain runs (the PC ingest page's
                       Update definitions button; docs/PCS_INGEST.md).
  outputs_ingest     — write the production record of what tasks produced,
                       and the registrar's worklist, from the payload reports
                       (hourly; docs/RUCIO_RESILIENCE.md, Measure 3).
  registrar          — complete the registrations the payload left pending
                       when the catalog could not be reached (hourly;
                       swf-epicprod docs/RUCIO_RESILIENCE.md, Measure 2).
  batch_log_capture  — fetch the condor event log of every failed and
                       never-started job whole into the file store, and prune
                       date directories past retention (nightly catalog_sync
                       chain step; docs/ERROR_ATTRIBUTION.md).
  sync_epicprod_inventory — refresh the monitor's ePIC production job/file
                       inventory and parsed failure diagnosis for a PanDA job.
  refresh_system_status — refresh cached System status rows for services,
                       agents, and external monitor endpoints.
  capture_system_snap — request a manual coherent Snapper capture at the next
                       aligned boundary; periodic capture runs independently.
  association_sweep  — batch-associate recent PanDA tasks with PCS campaign
                       tasks (manage.py sweep_panda_associations).
  catalog_sync       — the nightly composite: association sweep, Rucio
                       snapshot, EVGEN assimilation, questionnaire match,
                       progress refresh, in order; logs the chain summary
                       that serves as the catalog-freshness timestamp.
  health_ping        — liveness probe; replies 'pong' to reply_to.
  shutdown           — deliberate stop; exits EXIT_DELIBERATE so systemd leaves
                       the singleton down instead of restarting it.

See docs/EPICPROD_OPS.md.
"""
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from swf_common_lib.base_agent import BaseAgent

# Anycast control queue: one consumer handles each request exactly once.
OPS_QUEUE = os.environ.get("EPICPROD_OPS_QUEUE", "/queue/epicprod.ops")

# Monitor REST base for the epicprod action stream (same endpoint the shared
# REST log handler posts to).
MONITOR_HTTP_URL = os.environ.get("SWF_MONITOR_HTTP_URL", "http://localhost:8002")
ACTION_LOG_TIMEOUT = int(os.environ.get("EPICPROD_ACTION_LOG_TIMEOUT", "5"))
MONITOR_API_TOKEN = (os.environ.get("SWFMON_TOKEN")
                     or os.environ.get("SWF_MONITOR_TOKEN", ""))

# Managed scratch/cache root (shared with the doer and the web view).
SWF_TMP_DIR = os.environ.get("SWF_TMP_DIR", "/data/swf-tmp")
# Present while the nightly catalog_sync chain runs; deploy-swf-monitor.sh
# refuses to restart the agent then (2026-10-01: a deploy cut the chain).
CHAIN_MARKER = Path(os.environ.get("EPICPROD_CHAIN_MARKER",
                                   "/opt/swf-monitor/shared/run/catalog-sync.running"))

# Hard backstop on the doer subprocess. Longer than the doer's own xrdcp timeout
# so the doer fails first and cleanly; this only catches a wholly-wedged run.
FETCH_TIMEOUT = int(os.environ.get("EPICPROD_FETCH_TIMEOUT", "180"))

# Failure marker written into the cache dir; read by the web view to surface the
# error and bound retries. A later success replaces the whole dir, clearing it.
ERROR_MARKER = ".error"

# The standalone doers, shipped alongside this agent.
FETCH_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "cache-payload-log.py"
FETCH_NOTHING_THERE = 3   # its exit code when Rucio holds no log for the job
SUBMIT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "submit-prod-task.py"

# Backstop on the prun submission subprocess (sandbox upload + JEDI insert).
SUBMIT_TIMEOUT = int(os.environ.get("EPICPROD_SUBMIT_TIMEOUT", "300"))

# Client-API EVGEN submission doer (sidelines prun): assembles the sandbox
# (manifest + env + dispatcher + payload) and submits noInput+noOutput.
SUBMIT_EVGEN_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "submit-evgen-task.py"
SUBMIT_EVGEN_TIMEOUT = int(os.environ.get("EPICPROD_SUBMIT_EVGEN_TIMEOUT", "300"))
PANDA_TASK_OPERATION_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "panda-task-operation.py"
PANDA_TASK_OPERATION_TIMEOUT = int(os.environ.get("EPICPROD_PANDA_TASK_OPERATION_TIMEOUT", "120"))
# A Move PanDA accepted but the doer could not verify in its first wait is
# settled in the background: JEDI holds a large task in toreassign for an
# hour or more while it kills the waiting jobs (40856, 40857 on 2026-10-20),
# and the attempts those kills cost are repaid only once it has moved the
# task. The settles in progress are kept on disk and resumed after a restart.
REASSIGN_SETTLE_TIMEOUT = int(os.environ.get("EPICPROD_REASSIGN_SETTLE_TIMEOUT", str(8 * 3600)))
REASSIGN_SETTLE_POLL = 120
REASSIGN_SETTLES = Path(os.environ.get("EPICPROD_REASSIGN_SETTLES",
                                       "/opt/swf-monitor/shared/run/reassign-settles.json"))
_REASSIGN_SETTLES_LOCK = threading.Lock()
REASSIGN_SETTLING_REASON = (
    'PanDA accepted the Move and JEDI is still moving the task; the attempts '
    'its kills cost are repaid when it is done')

SANDBOX_KEEPALIVE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "panda-sandbox-keepalive.py"
SANDBOX_KEEPALIVE_TIMEOUT = int(os.environ.get("EPICPROD_SANDBOX_KEEPALIVE_TIMEOUT", "600"))
PANDA_TASK_BULK_SEND_INTERVAL = 1.0

# Update-from-Rucio doer: a live JLab Rucio fetch (current + last campaign) plus
# the per-task rematch — slow and network-bound, so generously bounded.
RUCIO_SNAPSHOT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rucio-snapshot-update.py"
RUCIO_SNAPSHOT_TIMEOUT = int(os.environ.get("EPICPROD_RUCIO_SNAPSHOT_TIMEOUT", "900"))
# Arrivals sweep: one created_after DID query per root — light and bounded.
RUCIO_ARRIVALS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rucio-arrivals-sweep.py"
RUCIO_ARRIVALS_TIMEOUT = int(os.environ.get("EPICPROD_RUCIO_ARRIVALS_TIMEOUT", "300"))
# Past-campaign output ingest: pull the epic-prod clone + idempotent re-import.
PAST_IMPORT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "epic-prod-past-import.py"
PAST_IMPORT_TIMEOUT = int(os.environ.get("EPICPROD_PAST_IMPORT_TIMEOUT", "600"))

FILE_EVENTS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "measure-file-events.py"
FILE_EVENTS_TIMEOUT = int(os.environ.get("EPICPROD_FILE_EVENTS_TIMEOUT", "3600"))

EARLIER_TRIES_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "take-out-earlier-tries.py"
EARLIER_TRIES_TIMEOUT = 3600
DELIVERY_DAILY_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "delivery-daily-rebuild.py"
DELIVERY_DAILY_TIMEOUT = int(os.environ.get("EPICPROD_DELIVERY_DAILY_TIMEOUT", "3600"))
REQUEST_SIZES_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "request-sizes-build.py"
REQUEST_SIZES_TIMEOUT = int(os.environ.get("EPICPROD_REQUEST_SIZES_TIMEOUT", "300"))
STORAGE_DOOR_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "storage-door-cycle.py"
STORAGE_DOOR_TIMEOUT = int(os.environ.get("EPICPROD_STORAGE_DOOR_TIMEOUT", "900"))
# The condor event log of a failed job is the only whole account of a
# batch-layer failure, and the harvester keeps it about eighteen days
# (docs/ERROR_ATTRIBUTION.md, Batch-layer records). The window covers the
# chain's own day with two hours of overlap.
BATCH_LOG_CAPTURE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "batch-log-capture.py"
BATCH_LOG_CAPTURE_TIMEOUT = int(os.environ.get("EPICPROD_BATCH_LOG_CAPTURE_TIMEOUT", "1800"))
HARVESTER_STDOUT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "harvester-stdout-capture.py"
HARVESTER_STDOUT_TIMEOUT = int(os.environ.get("EPICPROD_HARVESTER_STDOUT_TIMEOUT", "1800"))
WORKER_RECORD_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "worker-record-capture.py"
WORKER_RECORD_TIMEOUT = int(os.environ.get("EPICPROD_WORKER_RECORD_TIMEOUT", "1800"))
BATCH_LOG_CAPTURE_HOURS = os.environ.get("EPICPROD_BATCH_LOG_CAPTURE_HOURS", "26")
# The learning pass over the captured corpus, after the capture in the same
# chain so the day's logs are in it (docs/ERROR_ATTRIBUTION.md).
BATCH_LOG_LEARN_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "batch-log-learn.py"
BATCH_LOG_LEARN_TIMEOUT = int(os.environ.get("EPICPROD_BATCH_LOG_LEARN_TIMEOUT", "1800"))
SEGFAULT_INVENTORY_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-inventory.py"
SEGFAULT_INVENTORY_TIMEOUT = int(os.environ.get("EPICPROD_SEGFAULT_INVENTORY_TIMEOUT", "1800"))
SEGFAULT_INVENTORY_DAYS = int(os.environ.get("EPICPROD_SEGFAULT_INVENTORY_DAYS", "3"))
SEGFAULT_DIG_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-dig.py"
SEGFAULT_DIG_TIMEOUT = int(os.environ.get("EPICPROD_SEGFAULT_DIG_TIMEOUT", "3600"))
# The nightly notice to the swf sessions (SEGFAULT_DIAGNOSIS.md, Reproduction):
# the catalog census and the signatures awaiting a decision, one TJAI
# message after the inventory and the automatic dig.
SEGFAULT_NOTICE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-nightly-notice.py"
SEGFAULT_NOTICE_TIMEOUT = int(os.environ.get("EPICPROD_SEGFAULT_NOTICE_TIMEOUT", "300"))
# The nightly automatic study (SEGFAULT_DIAGNOSIS.md, Diagnosis): a traced
# signature no finding reads is studied once, largest first, this many a
# night; a frame a finding reads is marked covered instead.
SEGFAULT_STUDY_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-study-auto.py"
SEGFAULT_STUDY_AUTO = int(os.environ.get("EPICPROD_SEGFAULT_STUDY_AUTO", "3"))
# The automatic dig per night: one representative log per new signature,
# capped so a storm is not a thousand fetches (SEGFAULT_DIAGNOSIS.md).
SEGFAULT_DIG_AUTO = int(os.environ.get("EPICPROD_SEGFAULT_DIG_AUTO", "10"))
SEGFAULT_PACKAGE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-repro-package.py"
SEGFAULT_DIAGNOSIS_TRIGGER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-diagnosis-trigger.py"
SEGFAULT_DIAGNOSIS_ENFORCE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "segfault-diagnosis-enforce.py"
LIVE_WATCH_TRIGGER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "live-watch-trigger.py"
LIVE_WATCH_ENFORCE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "live-watch-enforce.py"
# The registrar (swf-epicprod docs/RUCIO_RESILIENCE.md, Measure 2): completes
# the registrations the payload left pending, hourly, and holds the only
# retry — one gentle attempt per job, then bounded attempts from one process.
STASH_DRAIN_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "stash-drain.py"
STASH_DRAIN_TIMEOUT = int(os.environ.get("EPICPROD_STASH_DRAIN_TIMEOUT", "1800"))
LOG_GRANT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "log-grant.py"
LOG_GRANT_TIMEOUT = int(os.environ.get("EPICPROD_LOG_GRANT_TIMEOUT", "60"))
LOG_RESCUE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "log-rescue.py"
LOG_RESCUE_TIMEOUT = int(os.environ.get("EPICPROD_LOG_RESCUE_TIMEOUT", "1800"))
CONTENT_VALIDATE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "content-validate.py"
CONTENT_VALIDATE_TIMEOUT = int(os.environ.get("EPICPROD_CONTENT_VALIDATE_TIMEOUT", "1800"))
# Acceptance of a dataset's content (swf-epicprod docs/EPICPROD_VALIDATION.md,
# Content validation): the operator's one action, executed here because it
# detaches files in the JLab catalog.
CONTENT_ACCEPT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "content-accept.py"
CONTENT_ACCEPT_TIMEOUT = int(os.environ.get("EPICPROD_CONTENT_ACCEPT_TIMEOUT", "900"))
# The node measurement fold (site-canary docs/MEASUREMENTS.md): every
# finished job's per-stage measures into the capability record, hourly.
NODE_MEASURE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "node-measure-ingest.py"
NODE_MEASURE_TIMEOUT = int(os.environ.get("EPICPROD_NODE_MEASURE_TIMEOUT", "1800"))
OUTPUTS_INGEST_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "outputs-ingest.py"
OUTPUTS_INGEST_TIMEOUT = int(os.environ.get("EPICPROD_OUTPUTS_INGEST_TIMEOUT", "900"))
OUTPUTS_INGEST_HOURS = os.environ.get("EPICPROD_OUTPUTS_INGEST_HOURS", "48")
REGISTRAR_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "registrar.py"
REGISTRAR_TIMEOUT = int(os.environ.get("EPICPROD_REGISTRAR_TIMEOUT", "1800"))
REGISTRAR_HOURS = os.environ.get("EPICPROD_REGISTRAR_HOURS", "48")

# The payload report sweep (swf-epicprod docs/JOB_REPORTING.md): hourly by
# design, a window with overlap, and never in a request path.
REPORT_SWEEP_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "report-sweep.py"
REPORT_SWEEP_TIMEOUT = int(os.environ.get("EPICPROD_REPORT_SWEEP_TIMEOUT", "900"))
REPORT_SWEEP_HOURS = os.environ.get("EPICPROD_REPORT_SWEEP_HOURS", "6")
STORAGE_SWEEP_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "storage-sweep.py"
# The pressure front's decision cycle (swf-epicprod
# docs/CONTINUOUS_PRODUCTION.md, The dispatcher), five-minutely by cron
# enqueue; shadow mode records decisions and submits nothing.
FRONT_CYCLE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "front-cycle.py"
GKE_PILOT_CYCLE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gke-pilot-cycle.py"
NODE_GUARD_TIMEOUT = int(os.environ.get("EPICPROD_NODE_GUARD_TIMEOUT", "240"))
NODE_GUARD_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "node-guard-cycle.py"
# The preemption close-out: a PanDA DB read, a store read per running Event
# Service job at the listed queues, and the PanDA client step for the quiet
# ones (its own 180 s bound inside).
DATASET_CHECK_TIMEOUT = int(os.environ.get("EPICPROD_DATASET_CHECK_TIMEOUT", "1200"))
DATASET_CHECK_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "dataset-check.py"
ES_CLOSEOUT_TIMEOUT = int(os.environ.get("EPICPROD_ES_CLOSEOUT_TIMEOUT", "240"))
ES_CLOSEOUT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "es-closeout-cycle.py"
# The declared record from CRIC: four bounded CRIC reads with the proxy
# and a few entry rows (CONTINUOUS_PRODUCTION.md, Declared downtime).
DECLARED_STATE_TIMEOUT = int(os.environ.get("EPICPROD_DECLARED_STATE_TIMEOUT", "300"))
DECLARED_STATE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "cric-declared-state.py"
FRONT_CYCLE_TIMEOUT = int(os.environ.get("EPICPROD_FRONT_CYCLE_TIMEOUT", "240"))
NERSC_ALLOCATION_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "nersc-allocation-read.py"
NERSC_ALLOCATION_TIMEOUT = int(os.environ.get("EPICPROD_NERSC_ALLOCATION_TIMEOUT", "120"))
JEV_NEIGHBORS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "jev-config-neighbors.py"
JEV_NEIGHBORS_TIMEOUT = int(os.environ.get("EPICPROD_JEV_NEIGHBORS_TIMEOUT", "3600"))
JEV_LIKE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "jev-like.py"
JEV_LIKE_TIMEOUT = int(os.environ.get("EPICPROD_JEV_LIKE_TIMEOUT", "120"))
GKE_PILOT_CYCLE_TIMEOUT = int(os.environ.get("EPICPROD_GKE_PILOT_CYCLE_TIMEOUT", "240"))
# An incremental pass is about 36 minutes plus its sixth of the dataset
# tier (about an hour at the pass's pacing, STORAGE.md); the nightly full
# pass lists the target campaigns' files. Three hours holds either.
STORAGE_SWEEP_TIMEOUT = int(os.environ.get("EPICPROD_STORAGE_SWEEP_TIMEOUT", "10800"))
# Removing datasets from a disk RSE (swf-epicprod docs/STORAGE.md): a
# preview reads two catalog records per matching dataset, a removal three
# plus the rule update; an hour holds a full campaign of either.
RSE_DELETION_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rse-deletion.py"
RSE_DELETION_TIMEOUT = int(os.environ.get("EPICPROD_RSE_DELETION_TIMEOUT", "3600"))
# How often a running removal writes its outcomes so far to the request.
RSE_DELETION_PROGRESS_S = 5


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


# The campaign configuration proposer (swf-monitor docs/PINGS.md, Pings
# with a remedy): pings and remedies for editions without a Standard
# Production configuration.
CONFIG_PROPOSER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "propose-campaign-configs.py"
CONFIG_PROPOSER_TIMEOUT = int(os.environ.get("EPICPROD_CONFIG_PROPOSER_TIMEOUT", "300"))
# The expiry proposers (PINGS.md, Entering a ping): a ping on each
# production credential's expiry and on each service host certificate,
# including one served without its issuing intermediate.
CREDENTIAL_PROPOSER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "propose-credential-pings.py"
CERTIFICATE_PROPOSER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "propose-certificate-pings.py"
EXPIRY_PROPOSER_TIMEOUT = int(os.environ.get("EPICPROD_EXPIRY_PROPOSER_TIMEOUT", "300"))
# A catalog_sync step that fails on a JLab Rucio authentication stall is run
# once more after this wait, one wait per chain (2026-09-04: a stall of a
# few minutes took out five steps in a row).
RUCIO_STALL_RETRY_WAIT = int(os.environ.get("EPICPROD_RUCIO_STALL_RETRY_WAIT", "300"))
RUCIO_STALL_MARKS = ('JLab Rucio auth failed', 'read operation timed out')

# Discrete events reach feed consumers through notice routing
# (swf-monitor docs/NOTICE_ROUTING.md): this agent only logs actions,
# carrying summary/severity/url attributes where a notice needs them;
# the router matches subscriptions and buffers per-subscriber notices.
CATALOG_IMPORT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pcs-catalog-import.py"
CATALOG_IMPORT_TIMEOUT = int(os.environ.get("EPICPROD_CATALOG_IMPORT_TIMEOUT", "1800"))
QUESTIONNAIRE_MATCH_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "update-questionnaire-matches.py"
QUESTIONNAIRE_MATCH_TIMEOUT = int(os.environ.get("EPICPROD_QUESTIONNAIRE_MATCH_TIMEOUT", "300"))
QUESTIONNAIRE_IMPORT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "import-questionnaires.py"
QUESTIONNAIRE_AUTOMATCH_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "match-questionnaires.py"
QUESTIONNAIRE_AUTOMATCH_TIMEOUT = int(os.environ.get("EPICPROD_AUTOMATCH_TIMEOUT", "1800"))
QUESTIONNAIRE_IMPORT_TIMEOUT = int(os.environ.get("EPICPROD_QUESTIONNAIRE_IMPORT_TIMEOUT", "120"))
CAMPAIGN_PROGRESS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "refresh-campaign-progress.py"
CAMPAIGN_PROGRESS_TIMEOUT = int(os.environ.get("EPICPROD_CAMPAIGN_PROGRESS_TIMEOUT", "300"))
ASSESSMENT_ENFORCE_TIMEOUT = int(os.environ.get("EPICPROD_ASSESSMENT_ENFORCE_TIMEOUT", "300"))
CAMPAIGN_PROGRESS_MIN_INTERVAL = int(os.environ.get("EPICPROD_CAMPAIGN_PROGRESS_MIN_INTERVAL", "300"))

# EVGEN-input assimilation doer: a live JLab Rucio fetch of epic:/EVGEN/* plus
# the per-dataset match — slow and network-bound, so generously bounded.
EVGEN_RUCIO_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "import_evgen_rucio.py"
EVGEN_RUCIO_TIMEOUT = int(os.environ.get("EPICPROD_EVGEN_RUCIO_TIMEOUT", "900"))

# EVGEN registration doer: door listing + per-file server-side checksums +
# Rucio writes as eicprod. Checksums are door round trips (~0.5 s each at
# four in flight), so a large directory takes minutes.
EVGEN_REGISTER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "register-evgen-rucio.py"
EVGEN_REGISTER_TIMEOUT = int(os.environ.get("EPICPROD_EVGEN_REGISTER_TIMEOUT", "3600"))

# Inventory refresh doer: a Django management command that reads PanDA/log
# evidence and writes monitor-side EpicProdJob/EpicProdFile rows.
MANAGE_PY = Path(__file__).resolve().parent.parent / "src" / "manage.py"
INVENTORY_TIMEOUT = int(os.environ.get("EPICPROD_INVENTORY_TIMEOUT", "180"))

# Association sweep: batch counterpart of the lazy per-view reconciliation —
# pulls directly submitted PanDA tasks into the catalog (management command).
ASSOCIATION_SWEEP_TIMEOUT = int(os.environ.get("EPICPROD_ASSOCIATION_SWEEP_TIMEOUT", "600"))
ASSOCIATION_SWEEP_DAYS = int(os.environ.get("EPICPROD_ASSOCIATION_SWEEP_DAYS", "14"))

# System status refresh doer: cached monitor/system rows, intentionally a
# standalone script rather than a Django management command.
SYSTEM_STATUS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "refresh-system-status.py"
SYSTEM_STATUS_TIMEOUT = int(os.environ.get("EPICPROD_SYSTEM_STATUS_TIMEOUT", "120"))
SYSTEM_STATUS_INTERVAL = int(os.environ.get("EPICPROD_SYSTEM_STATUS_INTERVAL", "300"))
SYSTEM_STATUS_INITIAL_DELAY = int(os.environ.get("EPICPROD_SYSTEM_STATUS_INITIAL_DELAY", "30"))

# Snapper capture doer: the agent is the independently supervised worker while
# PostgreSQL remains the source of component, cursor, and snap state. The doer
# reads per-scope opportunity and baseline values from SysConfig on every run.
SNAPPER_CAPTURE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "capture-system-snap.py"
SNAPPER_CAPTURE_TIMEOUT = int(os.environ.get("EPICPROD_SNAPPER_CAPTURE_TIMEOUT", "30"))
# One invocation per aligned opportunity boundary (snapper-ai PLAN.md
# Phase 5): the capture subprocess still decides due-ness from SysConfig;
# the agent only ticks. <= 0 disables periodic capture. The legacy
# EPICPROD_SNAPPER_POLL_SECONDS name is honored if set.
SNAPPER_OPPORTUNITY_SECONDS = int(
    os.environ.get("EPICPROD_SNAPPER_OPPORTUNITY_SECONDS")
    or os.environ.get("EPICPROD_SNAPPER_POLL_SECONDS")
    or "30")
SNAPPER_SCHEDULER_INITIAL_DELAY = int(os.environ.get("EPICPROD_SNAPPER_INITIAL_DELAY", "5"))
# The capture's own background pool, apart from the default one that slow
# production operations fill.
SNAPPER_QUEUE = 'snapper'
OPS_BACKGROUND_WORKERS = 16     # threads per background pool (SWF_AGENT_MAX_WORKERS overrides)

# Dedicated namespace config shipped beside the agent. A fixed 'prodops' namespace
# makes the singleton identifiable in the monitor and lets callers address it
# explicitly — every message to this agent carries namespace=prodops.
PRODOPS_CONFIG = Path(__file__).resolve().parent / "prodops.toml"

# Deliberate-shutdown sentinel: main() exits with this so systemd's
# RestartPreventExitStatus knows the stop was on purpose and must not restart.
# Distinct from 0 — a persistent agent exiting 0 unbidden is still a failure.
EXIT_DELIBERATE = 100


class EpicProdOpsAgent(BaseAgent):
    """Production operations agent — dispatches ops messages to handlers."""

    KNOWN_TYPES = {"fetch_payload_log", "submit_task", "submit_evgen_task",
                   "panda_task_operation", "panda_task_operations",
                   "rse_deletion",
                   "panda_sandbox_keepalive",
                   "rucio_snapshot_update", "evgen_rucio_update", "evgen_register",
                   "catalog_import",
                   "questionnaire_match_update", "campaign_progress_refresh",
                   "association_sweep", "catalog_sync", "questionnaire_import",
                   "questionnaire_automatch",
                   "sync_epicprod_inventory", "refresh_system_status",
                   "capture_system_snap",
                   "rucio_arrivals_sweep", "epic_prod_past_import",
                   "file_events_measure", "delivery_daily_rebuild", "earlier_tries",
                   "request_sizes_build",
                   "storage_door_cycle",
                   "batch_log_capture", "batch_log_learn",
                   "segfault_inventory", "segfault_dig", "segfault_study", "segfault_notice", "segfault_package",
                   "segfault_diagnose", "segfault_diagnosis_completed",
                   "report_sweep", "outputs_ingest", "registrar",
                   "content_validate", "content_accept", "dataset_check", "stash_drain", "log_grant",
                   "log_rescue",
                   "node_measure_ingest", "dataset_definitions_sweep",
                   "storage_sweep", "campaign_config_propose",
                   "credential_ping_propose", "certificate_ping_propose",
                   "assessment_completed", "front_cycle", "node_guard_cycle",
                   "harvester_stdout_capture", "cric_declared_state",
                   "es_closeout_cycle", "worker_record_capture",
                   "gke_pilot_cycle", "nersc_allocation_read",
                   "jev_config_neighbors", "jev_like",
                   "live_watch", "live_watch_completed",
                   "health_ping", "shutdown"}

    def __init__(self):
        # System-level singleton (not a per-user testbed agent): its namespace is
        # the fixed 'prodops' from PRODOPS_CONFIG, so it is identifiable in the
        # monitor and callers address it explicitly. See docs/EPICPROD_OPS.md.
        # Each background pool's threads: BaseAgent's default of four held
        # the day's submissions, Moves, drains and sweeps (2026-10-26: 112
        # submissions and 77 task operations in 24 h) and queued the rest
        # behind them for minutes. The doers are subprocesses that mostly
        # wait on PanDA, Rucio and JLab; sixteen fit the host (8 cores, 15 GB)
        # and both databases with room to spare.
        os.environ.setdefault('SWF_AGENT_MAX_WORKERS', str(OPS_BACKGROUND_WORKERS))
        super().__init__(agent_type="PRODOPS", subscription_queue=OPS_QUEUE,
                         config_path=str(PRODOPS_CONFIG))
        self._deliberate = False
        self._campaign_progress_last_start = 0
        # Removals from a disk RSE: the request running on each RSE, and
        # the lock its request files are written under.
        self._rse_deletion_lock = threading.RLock()
        self._rse_deletion_running = {}
        self._action_log_session = requests.Session()
        self._system_status_thread = threading.Thread(
            target=self._system_status_periodic_loop,
            name="system-status-refresh",
            daemon=True,
        )
        self._system_status_thread.start()
        self._snapper_capture_thread = threading.Thread(
            target=self._snapper_capture_periodic_loop,
            name="snapper-capture",
            daemon=True,
        )
        self._snapper_capture_thread.start()

    def on_message(self, frame):
        message_data, msg_type = self.log_received_message(frame, known_types=self.KNOWN_TYPES)
        if message_data is None:          # namespace-filtered — ignore
            return
        handler = getattr(self, f"_handle_{msg_type}", None)
        if handler is None:
            self.logger.warning(f"PRODOPS: no handler for msg_type '{msg_type}'")
            return
        # Handlers return immediately: control messages (health_ping/shutdown) act
        # inline; work messages (fetch_payload_log/submit_task) validate here and
        # enqueue their doer via run_in_background, so the receiver thread is never
        # blocked. The worker pool drives PROCESSING state — no processing() wrap.
        try:
            handler(message_data)
        except Exception as e:
            self.logger.error(f"PRODOPS: handler '{msg_type}' raised: {e}")

    # -- handlers ------------------------------------------------------------

    def _handle_health_ping(self, m):
        """Liveness probe: reply 'pong' to the caller's reply_to queue.

        The cleaner-killer cron pings over the bus — for a messaging service the
        message path *is* the health — and restarts the unit if no pong arrives.
        Replies via conn.send directly, mirroring the agent-manager's ping reply.
        """
        reply_to = m.get("reply_to")
        if not reply_to:
            self.logger.warning("PRODOPS health_ping: no reply_to, dropping")
            return
        pong = {"msg_type": "pong", "agent": self.agent_name, "pid": self.pid}
        self.conn.send(destination=reply_to, body=json.dumps(pong))
        self.logger.info(f"PRODOPS health_ping -> pong to {reply_to}")

    def _handle_shutdown(self, m):
        """Deliberate-shutdown back door. An operator (or controller) can ask the
        singleton to step down over the bus; we unwind through BaseAgent's normal
        SIGTERM path and main() then exits EXIT_DELIBERATE so systemd
        (RestartPreventExitStatus) leaves it stopped instead of restarting it.
        Distinct from `systemctl stop`, the host-level back door."""
        self.logger.warning(
            f"PRODOPS: deliberate shutdown requested by {m.get('sender', '?')}")
        self._log_action('agent_shutdown', username=str(m.get('sender') or ''),
                         sublevel='high', live_default=True, level=logging.WARNING)
        self._deliberate = True
        os.kill(self.pid, signal.SIGTERM)   # reuse BaseAgent's graceful unwind

    def _handle_fetch_payload_log(self, m):
        """Validate, then run the fetch on the worker pool — it blocks on Rucio
        + xrootd. Deduped per job so two requests for the same job don't extract
        into one cache dir at once."""
        missing = [k for k in ("scope", "lfn", "jeditaskid", "pandaid") if not m.get(k)]
        if missing:
            self.logger.error(f"PRODOPS fetch_payload_log: missing fields {missing}")
            return
        self.run_in_background(
            self._do_fetch_payload_log, m,
            dedup_key=f"fetch:{m['jeditaskid']}:{m['pandaid']}",
            label=f"fetch_payload_log pandaid={m['pandaid']}")

    def _do_fetch_payload_log(self, m):
        """Fetch + cache one job's payload log via the standalone helper."""
        jobdir = os.path.join(SWF_TMP_DIR, "panda-logs", str(m["jeditaskid"]), str(m["pandaid"]))
        cmd = [
            sys.executable, str(FETCH_SCRIPT),
            "--scope", str(m["scope"]),
            "--lfn", str(m["lfn"]),
            "--jeditaskid", str(m["jeditaskid"]),
            "--pandaid", str(m["pandaid"]),
        ]
        if m.get("force"):           # operator override: re-fetch even if cached
            cmd.append("--force")
        self.logger.info(f"PRODOPS fetch_payload_log: pandaid={m['pandaid']} task={m['jeditaskid']}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=FETCH_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS fetch_payload_log TIMEOUT after {FETCH_TIMEOUT}s pandaid={m['pandaid']}")
            self._mark_error(jobdir, f"fetch timed out after {FETCH_TIMEOUT}s")
            self._log_action('payload_log_fetch', t0, outcome='timeout',
                             reason=f'timed out after {FETCH_TIMEOUT}s',
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             username=str(m.get('requested_by') or ''),
                             sublevel='normal',
                             level=logging.ERROR, jeditaskid=str(m['jeditaskid']))
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  cache-payload-log: {line}")
        if p.returncode == FETCH_NOTHING_THERE and m.get("log_bytes") == 0:
            # PanDA's record says the job wrote no log, and Rucio agrees: the
            # answer to the request, not a failure of the fetch.
            reason = "no log was written for this job: PanDA records its log with size 0"
            self._mark_error(jobdir, reason)
            self._log_action('payload_log_fetch', t0, outcome='no_log',
                             reason=reason,
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             username=str(m.get('requested_by') or ''),
                             jeditaskid=str(m['jeditaskid']))
        elif p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS fetch_payload_log FAILED rc={p.returncode} pandaid={m['pandaid']}")
            self._mark_error(jobdir, reason)
            self._log_action('payload_log_fetch', t0, outcome='error',
                             reason=reason,
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             username=str(m.get('requested_by') or ''),
                             sublevel='normal',
                             level=logging.ERROR, jeditaskid=str(m['jeditaskid']))
        else:
            self._log_action('payload_log_fetch', t0,
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             username=str(m.get('requested_by') or ''),
                             sublevel='normal',
                             jeditaskid=str(m['jeditaskid']))
            self.logger.info(f"PRODOPS fetch_payload_log done: pandaid={m['pandaid']}")
            # Push completion to the browser via the SSE relay (rides the topic
            # the monitor consumes; the page matches on pandaid). See docs/SSE_PUSH.md.
            self.send_message('/topic/epictopic', {
                'msg_type': 'payload_log_ready',
                'pandaid': str(m['pandaid']),
                'jeditaskid': str(m['jeditaskid']),
            })

    def _handle_submit_task(self, m):
        """Validate, then run the submission on the worker pool. Deduped per
        task so two near-simultaneous triggers can't fire two submissions —
        the status / panda_task_id gates close that window later; this closes
        the in-flight window at the agent."""
        task_name = m.get("task_name")
        if not task_name:
            self.logger.error("PRODOPS submit_task: missing task_name")
            return
        self.run_in_background(
            self._do_submit_task, m,
            dedup_key=f"submit:{task_name}", label=f"submit_task {task_name}")

    def _do_submit_task(self, m):
        """Submit one PCS ProdTask to PanDA via the standalone doer.

        The web tier ('Submit to PanDA') publishes {task_name}; the doer
        fetches the prun command from PCS, runs it non-interactively with the
        cached long-lived production token, and records the jediTaskID back.
        We hold the token; the web tier structurally cannot. The outcome lands
        on the ProdTask (panda_task_id + status) via record-submission, which
        the UI reads — so, like fetch_payload_log, there is no bus reply."""
        task_name = m["task_name"]
        cmd = [sys.executable, str(SUBMIT_SCRIPT), "--task-name", str(task_name)]
        if m.get("owner"):          # names the caller of the record write without a token
            cmd += ["--owner", str(m["owner"])]
        self.logger.info(f"PRODOPS submit_task: {task_name}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=SUBMIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS submit_task TIMEOUT after {SUBMIT_TIMEOUT}s: {task_name}")
            # NO silent failure: tell the waiting page the submission timed out.
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_failed', 'task_name': task_name,
                'reason': f'submission timed out after {SUBMIT_TIMEOUT}s'})
            self._log_action('task_submit', t0, outcome='timeout',
                             reason=f'timed out after {SUBMIT_TIMEOUT}s',
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
            return
        stderr = p.stderr or ""
        for line in stderr.splitlines():
            self.logger.info(f"  submit-prod-task: {line}")
        jedi_task_id = (p.stdout or '').strip()
        reason = self._derive_reason(p)
        # Every outcome emits an event over the SSE relay (docs/SSE_PUSH.md) so the
        # compose page is never left polling a submission that already resolved.
        if p.returncode == 0 and jedi_task_id:
            self.logger.info(
                f"PRODOPS submit_task done: {task_name} -> jediTaskID={jedi_task_id}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submitted',
                'task_name': task_name, 'jedi_task_id': jedi_task_id})
            self._log_action('task_submit', t0,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, jedi_task_id=jedi_task_id)
        elif p.returncode == 7 and jedi_task_id:
            # Submitted to PanDA, but the record-back POST failed after retries —
            # an orphan. Surface the id; the task stays ready/unrecorded and
            # record-submission is idempotent, so it can be re-recorded.
            self.logger.error(
                f"PRODOPS submit_task UNRECORDED: {task_name} submitted as "
                f"jediTaskID={jedi_task_id} but record-back failed")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_unrecorded', 'task_name': task_name,
                'jedi_task_id': jedi_task_id, 'reason': reason})
            self._log_action('task_submit', t0, outcome='unrecorded',
                             reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR,
                             jedi_task_id=jedi_task_id)
        else:
            self.logger.error(f"PRODOPS submit_task FAILED rc={p.returncode}: {task_name}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_failed',
                'task_name': task_name, 'reason': reason})
            self._log_action('task_submit', t0, outcome='error',
                             reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)

    def _handle_submit_evgen_task(self, m):
        """Validate, then run the client-API EVGEN submission on the worker
        pool. This is the live Submit-button path (prun is sidelined). Deduped
        per task so two near-simultaneous triggers can't fire two submissions;
        a tail (swf-epicprod prodtask_submit_tail) is deduped per attempt, so
        one queued with its task is not skipped as a repeat (p4499's tail,
        2026-10-28)."""
        task_name = m.get("task_name")
        if not task_name:
            self.logger.error("PRODOPS submit_evgen_task: missing task_name")
            return
        key = f"submit:{task_name}"
        if m.get("tail"):
            key += f":tail:{m.get('panda_tasks_id')}"
        self.run_in_background(
            self._do_submit_evgen_task, m,
            dedup_key=key, label=f"submit_evgen_task {task_name}")

    def _do_submit_evgen_task(self, m):
        """Submit one PCS ProdTask to PanDA via the client-API EVGEN doer.

        The doer fetches the EVGEN spec from PCS, assembles the sandbox
        (manifest + env + dispatcher + payload), and submits noInput+noOutput
        with the cached production token; the payload stages its EVGEN input and
        self-registers RECO to JLab Rucio. Outcome lands on the ProdTask
        (panda_task_id + status) via record-submission, and every outcome emits
        the same SSE events as the prun path, so the compose page is unchanged
        and never left polling. The monitor URL and token travel in the
        agent's environment (SWF_MONITOR_URL, SWFMON_TOKEN)."""
        task_name = m["task_name"]
        cmd = [sys.executable, str(SUBMIT_EVGEN_SCRIPT), "--task-name", str(task_name)]
        if m.get("panda_tasks_id"):
            cmd += ["--panda-tasks-id", str(m["panda_tasks_id"])]
        if m.get("owner"):          # names the caller of the record write without a token
            cmd += ["--owner", str(m["owner"])]
        if m.get("residual"):       # residual .tryN over the undelivered remainder
            cmd += ["--residual"]
        self.logger.info(f"PRODOPS submit_evgen_task: {task_name}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=SUBMIT_EVGEN_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS submit_evgen_task TIMEOUT after {SUBMIT_EVGEN_TIMEOUT}s: {task_name}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_failed', 'task_name': task_name,
                'reason': f'submission timed out after {SUBMIT_EVGEN_TIMEOUT}s'})
            self._log_action('evgen_task_submit', t0, outcome='timeout',
                             reason=f'timed out after {SUBMIT_EVGEN_TIMEOUT}s',
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
            return
        stderr = p.stderr or ""
        for line in stderr.splitlines():
            self.logger.info(f"  submit-evgen-task: {line}")
        jedi_task_id = (p.stdout or '').strip()
        reason = self._derive_reason(p)
        if p.returncode == 0 and jedi_task_id:
            self.logger.info(
                f"PRODOPS submit_evgen_task done: {task_name} -> jediTaskID={jedi_task_id}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submitted',
                'task_name': task_name, 'jedi_task_id': jedi_task_id})
            self._log_action('evgen_task_submit', t0,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, jedi_task_id=jedi_task_id)
        elif p.returncode == 7 and jedi_task_id:
            # Submitted, but the record-back POST failed after retries — an
            # orphan; surface the id (record-submission is idempotent).
            self.logger.error(
                f"PRODOPS submit_evgen_task UNRECORDED: {task_name} submitted as "
                f"jediTaskID={jedi_task_id} but record-back failed")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_unrecorded', 'task_name': task_name,
                'jedi_task_id': jedi_task_id, 'reason': reason})
            self._log_action('evgen_task_submit', t0, outcome='unrecorded',
                             reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR,
                             jedi_task_id=jedi_task_id)
        else:
            self.logger.error(f"PRODOPS submit_evgen_task FAILED rc={p.returncode}: {task_name}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'prodtask_submit_failed',
                'task_name': task_name, 'reason': reason})
            self._log_action('evgen_task_submit', t0, outcome='error',
                             reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=str(m.get('owner') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)

    def _handle_panda_task_operation(self, m):
        """Run a PanDA-native operation on an existing JEDI task."""
        operation = m.get("operation")
        task_name = m.get("task_name")
        jedi_task_id = m.get("jedi_task_id")
        if operation not in ("increase_attempts", "retry_failures", "pause", "resume", "finish",
                             "reassign"):
            self.logger.error(f"PRODOPS panda_task_operation: bad operation {operation!r}")
            return
        if not task_name or not jedi_task_id:
            self.logger.error("PRODOPS panda_task_operation: missing task_name/jedi_task_id")
            return
        self.run_in_background(
            self._do_panda_task_operation, m,
            dedup_key=f"panda-op:{operation}:{jedi_task_id}",
            label=f"panda_task_operation {operation} {jedi_task_id}")

    def _do_panda_task_operation(self, m):
        operation = m["operation"]
        task_name = str(m["task_name"])
        jedi_task_id = str(m["jedi_task_id"])
        move_sites = ({'previous_site': str(m.get('previous_site') or ''),
                       'site': str(m.get('site') or '')}
                      if operation == 'reassign' else {})
        cmd = [
            sys.executable, str(PANDA_TASK_OPERATION_SCRIPT),
            "--operation", operation,
            "--jedi-task-id", jedi_task_id,
            "--timeout", str(PANDA_TASK_OPERATION_TIMEOUT),
        ]
        if operation == "increase_attempts":
            cmd += ["--increase", str(m.get("increase") or 1)]
        if operation == "retry_failures" and m.get("new_parameters"):
            cmd += ["--new-parameters", json.dumps(m["new_parameters"])]
        if operation == "reassign":
            cmd += ["--site", str(m.get("site") or ""),
                    "--mode", str(m.get("mode") or "soft")]

        self.logger.info(
            f"PRODOPS panda_task_operation: {operation} task={task_name} "
            f"jediTaskID={jedi_task_id}")
        t0 = time.monotonic()
        operation_id = str(m.get('operation_id') or '')
        is_state_change = operation in ('pause', 'resume', 'finish', 'reassign')
        if is_state_change:
            self._record_panda_operation_state(operation_id, 'running')
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=PANDA_TASK_OPERATION_TIMEOUT + 30)
        except subprocess.TimeoutExpired:
            reason = f'operation timed out after {PANDA_TASK_OPERATION_TIMEOUT}s'
            self.logger.error(
                f"PRODOPS panda_task_operation TIMEOUT: {operation} {jedi_task_id}")
            if is_state_change:
                self._record_panda_operation_state(
                    operation_id, 'timeout', diagnostic=reason)
            self.send_message('/topic/epictopic', {
                'msg_type': 'panda_task_operation_done',
                'task_name': task_name, 'jedi_task_id': jedi_task_id,
                'operation_id': operation_id,
                'operation': operation, 'status': 'timeout',
                'ok': False, 'error': reason})
            self._log_action('panda_task_operation', t0, outcome='timeout',
                             reason=reason,
                             subject_type='panda_task', subject_key=jedi_task_id,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR,
                             operation=operation, task_name=task_name,
                             **move_sites,
                             url=f'/panda/tasks/{jedi_task_id}/')
            return

        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  panda-task-operation: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  panda-task-operation: {line}")
        result = {}
        if is_state_change:
            try:
                result = json.loads((p.stdout or '').strip().splitlines()[-1])
            except (IndexError, json.JSONDecodeError):
                result = {}
        if operation == 'reassign':
            move_sites['previous_site'] = str(result.get('previous_site')
                                              or move_sites['previous_site'])
        if p.returncode == 0:
            summary = (p.stdout or "").strip()
            if is_state_change and not result.get('verified'):
                reason = ('PanDA accepted the request but the task state was '
                          'not verified before the deadline')
                if operation == 'reassign':
                    reason = REASSIGN_SETTLING_REASON
                observed_status = str(result.get('observed_status') or '')
                self.logger.warning(
                    f"PRODOPS panda_task_operation UNVERIFIED: {operation} "
                    f"{jedi_task_id} observed={observed_status or 'unknown'}")
                self._record_panda_operation_state(
                    operation_id, 'unverified', diagnostic=reason,
                    observed_status=observed_status,
                    evidence={'panda_diagnostic': result.get('diagnostic', ''), **move_sites})
                self.send_message('/topic/epictopic', {
                    'msg_type': 'panda_task_operation_done',
                    'operation_id': operation_id,
                    'task_name': task_name, 'jedi_task_id': jedi_task_id,
                    'operation': operation, 'status': 'unverified',
                    'observed_status': observed_status,
                    'accepted': True, 'ok': False, 'error': reason})
                # A Move JEDI is still carrying out is its normal course
                # (Torre Wenaus, 2026-10-29: "a move is normal ops, should
                # be info level"); a Move that never lands is an ERROR below.
                self._log_action(
                    'panda_task_operation', t0, outcome='unverified',
                    reason=reason, subject_type='panda_task',
                    subject_key=jedi_task_id,
                    username=str(m.get('created_by') or ''),
                    sublevel='high', live_default=True,
                    level=logging.INFO if operation == 'reassign' else logging.WARNING,
                    operation=operation, task_name=task_name,
                    **move_sites,
                    observed_status=observed_status,
                    url=f'/panda/tasks/{jedi_task_id}/')
                if operation == 'reassign':
                    self._settle_reassign_later({
                        'operation_id': operation_id,
                        'jedi_task_id': jedi_task_id, 'task_name': task_name,
                        'site': str(m.get('site') or ''),
                        'previous_site': move_sites['previous_site'],
                        'mode': str(m.get('mode') or 'soft'),
                        'created_by': str(m.get('created_by') or ''),
                        'since': time.time()})
                return
            observed_status = str(result.get('observed_status') or '')
            self.logger.info(
                f"PRODOPS panda_task_operation done: {operation} {jedi_task_id}")
            if is_state_change:
                evidence = {'panda_diagnostic': result.get('diagnostic', '')}
                if operation == 'reassign':
                    evidence.update({k: result.get(k, '') for k in (
                        'site', 'mode', 'previous_site', 'observed_site')})
                self._record_panda_operation_state(
                    operation_id, 'verified', observed_status=observed_status,
                    diagnostic=str(result.get('diagnostic') or ''),
                    evidence=evidence)
            self.send_message('/topic/epictopic', {
                'msg_type': 'panda_task_operation_done',
                'operation_id': operation_id,
                'task_name': task_name, 'jedi_task_id': jedi_task_id,
                'operation': operation,
                'status': 'verified' if is_state_change else 'done',
                'observed_status': observed_status,
                'ok': True, 'summary': summary})
            # Every ok outcome carries the human line the feed and the
            # notices show; the task page is the event's subject URL.
            ok_bits = {'url': f'/panda/tasks/{jedi_task_id}/'}
            if is_state_change:
                verb = {'pause': 'paused', 'resume': 'resumed', 'finish': 'finishing',
                        'reassign': f'remaining work moved to {m.get("site")}'}.get(operation, operation)
                ok_bits['summary'] = (
                    f'{verb}; observed PanDA state: '
                    f'{observed_status or "unknown"}')
            elif operation == 'retry_failures':
                ok_bits['summary'] = 'PanDA accepted the failure retry'
            elif operation == 'increase_attempts':
                ok_bits['summary'] = (
                    f'attempt limit raised by {m.get("increase") or 1}')
            self._log_action('panda_task_operation', t0,
                             subject_type='panda_task', subject_key=jedi_task_id,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             operation=operation, task_name=task_name,
                             **move_sites,
                             **ok_bits)
        else:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS panda_task_operation FAILED rc={p.returncode}: "
                f"{operation} {jedi_task_id}")
            if is_state_change:
                self._record_panda_operation_state(
                    operation_id, 'failed', diagnostic=reason,
                    observed_status=str(result.get('observed_status') or ''),
                    evidence={'panda_diagnostic': result.get('diagnostic', '')})
            self.send_message('/topic/epictopic', {
                'msg_type': 'panda_task_operation_done',
                'operation_id': operation_id,
                'task_name': task_name, 'jedi_task_id': jedi_task_id,
                'operation': operation, 'status': 'failed',
                'ok': False, 'error': reason})
            self._log_action('panda_task_operation', t0, outcome='error',
                             reason=reason,
                             url=f'/panda/tasks/{jedi_task_id}/',
                             subject_type='panda_task', subject_key=jedi_task_id,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR,
                             operation=operation, task_name=task_name, **move_sites)

    def _handle_panda_task_operations(self, m):
        """Run one paced batch of scalar PanDA pause/resume commands."""
        operation = m.get('operation')
        items = m.get('items')
        batch_id = str(m.get('batch_id') or '')
        if operation not in ('pause', 'resume', 'retry_failures', 'finish',
                             'reassign'):
            self.logger.error(
                f"PRODOPS panda_task_operations: bad operation {operation!r}")
            return
        if not batch_id or not isinstance(items, list) or not items:
            self.logger.error(
                "PRODOPS panda_task_operations: missing batch_id/items")
            return
        if any(not item.get('operation_id') or not item.get('jedi_task_id')
               for item in items):
            self.logger.error(
                "PRODOPS panda_task_operations: invalid batch item")
            return
        self.run_in_background(
            self._do_panda_task_operations, m,
            dedup_key=f'panda-bulk:{batch_id}',
            label=f'panda_task_operations {operation} {len(items)} tasks')

    def _do_panda_task_operations(self, m):
        operation = str(m['operation'])
        items = list(m['items'])
        move_sites = ({
            'previous_site': ', '.join(sorted({str(item.get('previous_site') or 'source unavailable')
                                               for item in items})),
            'site': str(m.get('site') or ''),
        } if operation == 'reassign' else {})
        batch_id = str(m['batch_id'])
        username = str(m.get('created_by') or '')
        task_ids = [str(item['jedi_task_id']) for item in items]
        if len(task_ids) <= 8:
            subject_label = f"PanDA tasks {', '.join(task_ids)}"
        else:
            subject_label = f"{len(task_ids)} PanDA tasks"
        notice_subject = {
            'subject_type': 'panda_task_batch',
            'subject_key': batch_id,
            'subject_label': subject_label,
            'batch_id': batch_id,
            'jedi_task_ids': task_ids,
        }
        paced_seconds = max(
            0, int(PANDA_TASK_BULK_SEND_INTERVAL * (len(items) - 1) + 0.999))
        doer_timeout = PANDA_TASK_OPERATION_TIMEOUT + paced_seconds
        cmd = [
            sys.executable, str(PANDA_TASK_OPERATION_SCRIPT),
            '--batch',
            '--operation', operation,
            '--send-interval', str(PANDA_TASK_BULK_SEND_INTERVAL),
            '--timeout', str(doer_timeout),
        ]
        # A failure retry may carry changed resource requirements
        # (memory, wall time) for every task of the batch.
        if operation == 'retry_failures' and m.get('new_parameters'):
            cmd += ['--new-parameters', json.dumps(m['new_parameters'])]
        # A bulk Move sends every task of the batch to one queue.
        if operation == 'reassign':
            cmd += ['--site', str(m.get('site') or ''),
                    '--mode', str(m.get('mode') or 'soft')]
        for item in items:
            self._record_panda_operation_state(item['operation_id'], 'running')
        self.logger.info(
            f"PRODOPS panda_task_operations: {operation} batch={batch_id} "
            f"tasks={len(items)} interval={PANDA_TASK_BULK_SEND_INTERVAL}s")
        t0 = time.monotonic()
        try:
            process = subprocess.run(
                cmd, input=json.dumps(items), capture_output=True, text=True,
                timeout=doer_timeout + 30)
        except subprocess.TimeoutExpired:
            reason = f'bulk operation timed out after {doer_timeout}s'
            for item in items:
                self._settle_panda_bulk_item(
                    m, item, 'timeout', diagnostic=reason)
            self._log_action(
                'panda_task_operation', t0, outcome='timeout', reason=reason,
                username=username, sublevel='high', live_default=False,
                level=logging.ERROR, operation=operation, tasks=len(items),
                **move_sites,
                summary=f'0/{len(items)} verified · {len(items)} timed out',
                url='/panda/tasks/', **notice_subject)
            return

        for line in (process.stderr or '').splitlines():
            self.logger.info(f'  panda-task-operations: {line}')
        try:
            output = json.loads((process.stdout or '').strip().splitlines()[-1])
            result_rows = output.get('results') or []
        except (AttributeError, IndexError, json.JSONDecodeError):
            result_rows = []
        by_operation_id = {
            str(row.get('operation_id') or ''): row
            for row in result_rows
            if isinstance(row, dict)
        }
        counts = {'verified': 0, 'failed': 0, 'unverified': 0}
        process_reason = self._derive_reason(process) if process.returncode else ''
        for item in items:
            result = by_operation_id.get(str(item['operation_id']))
            if not result:
                status = 'failed'
                diagnostic = process_reason or 'No result returned for task.'
            elif not result.get('accepted'):
                status = 'failed'
                diagnostic = str(result.get('diagnostic') or 'PanDA refused the request.')
            elif result.get('verified'):
                status = 'verified'
                diagnostic = str(result.get('diagnostic') or '')
            else:
                status = 'unverified'
                diagnostic = ('PanDA accepted the request but the task state '
                              'was not verified before the deadline')
                if operation == 'reassign':
                    diagnostic = REASSIGN_SETTLING_REASON
            counts[status] = counts.get(status, 0) + 1
            self._settle_panda_bulk_item(
                m, item, status,
                diagnostic=diagnostic,
                observed_status=str((result or {}).get('observed_status') or ''),
                evidence={
                    'panda_diagnostic': str(
                        (result or {}).get('diagnostic') or ''),
                    'status_diagnostic': str(
                        (result or {}).get('status_diagnostic') or ''),
                },
            )
            if operation == 'reassign' and status == 'unverified':
                self._settle_reassign_later({
                    'operation_id': str(item['operation_id']),
                    'jedi_task_id': str(item['jedi_task_id']),
                    'task_name': str(item.get('task_name') or ''),
                    'site': str(m.get('site') or ''),
                    'previous_site': str((result or {}).get('previous_site')
                                         or item.get('previous_site') or ''),
                    'mode': str(m.get('mode') or 'soft'),
                    'created_by': username, 'since': time.time()})
        problems = counts.get('failed', 0) + counts.get('unverified', 0)
        outcome = 'ok' if not problems else 'error'
        # The human count line the batch notice shows (notice routing).
        parts = [f"{counts.get('verified', 0)}/{len(items)} verified"]
        for label in ('failed', 'unverified'):
            if counts.get(label):
                parts.append(f"{counts[label]} {label}")
        self._log_action(
            'panda_task_operation', t0, outcome=outcome,
            reason=(f'{problems} task outcomes were not verified'
                    if problems else ''),
            username=username, sublevel='high', live_default=False,
            level=logging.WARNING if problems else logging.INFO,
            operation=operation, tasks=len(items),
            **move_sites,
            summary=' · '.join(parts), url='/panda/tasks/',
            **notice_subject, **counts)

    def register_subscriber(self):
        """Register on the bus, then resume the Move settles a restart cut."""
        super().register_subscriber()
        self._resume_reassign_settles()

    def _reassign_settles(self):
        try:
            with open(REASSIGN_SETTLES) as f:
                settles = json.load(f)
            return settles if isinstance(settles, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            self.logger.error(f"PRODOPS could not read {REASSIGN_SETTLES}: {e}")
            return {}

    def _store_reassign_settle(self, operation_id, settle):
        """Add (settle) or remove (None) one pending settle on disk."""
        with _REASSIGN_SETTLES_LOCK:
            settles = self._reassign_settles()
            if settle is None:
                settles.pop(operation_id, None)
            else:
                settles[operation_id] = settle
            try:
                REASSIGN_SETTLES.parent.mkdir(parents=True, exist_ok=True)
                tmp = REASSIGN_SETTLES.with_suffix('.tmp')
                with open(tmp, 'w') as f:
                    json.dump(settles, f)
                os.replace(tmp, REASSIGN_SETTLES)
            except OSError as e:
                self.logger.error(f"PRODOPS could not write {REASSIGN_SETTLES}: {e}")

    def _settle_reassign_later(self, settle):
        """Watch a Move the doer could not verify in its first wait, and
        repay the attempts its kills cost once JEDI has moved the task."""
        self._store_reassign_settle(settle['operation_id'], settle)
        self._start_reassign_settle(settle)

    def _start_reassign_settle(self, settle):
        self.run_in_background(
            self._do_settle_reassign, settle,
            dedup_key=f"panda-settle:{settle['jedi_task_id']}",
            label=f"reassign settle {settle['jedi_task_id']}",
            queue='reassign_settle')

    def _resume_reassign_settles(self):
        with _REASSIGN_SETTLES_LOCK:
            settles = self._reassign_settles()
        for settle in settles.values():
            self.logger.info(
                f"PRODOPS resuming the Move settle of {settle.get('jedi_task_id')} "
                f"to {settle.get('site')}")
            self._start_reassign_settle(settle)

    def _do_settle_reassign(self, settle):
        operation_id = str(settle['operation_id'])
        jedi_task_id = str(settle['jedi_task_id'])
        task_name = str(settle.get('task_name') or '')
        site = str(settle.get('site') or '')
        move_sites = {'previous_site': str(settle.get('previous_site') or ''), 'site': site}
        left = int(REASSIGN_SETTLE_TIMEOUT - (time.time() - float(settle.get('since') or 0)))
        t0 = time.monotonic()
        result = {}
        if left > 0:
            cmd = [
                sys.executable, str(PANDA_TASK_OPERATION_SCRIPT),
                '--operation', 'reassign_settle',
                '--jedi-task-id', jedi_task_id,
                '--site', site, '--mode', str(settle.get('mode') or 'soft'),
                '--verify-timeout', str(left),
                '--poll-interval', str(REASSIGN_SETTLE_POLL),
                '--timeout', str(left + PANDA_TASK_OPERATION_TIMEOUT),
            ]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True,
                                   timeout=left + PANDA_TASK_OPERATION_TIMEOUT + 60)
                for line in (p.stderr or '').splitlines():
                    self.logger.info(f'  reassign settle: {line}')
                result = json.loads((p.stdout or '').strip().splitlines()[-1])
            except subprocess.TimeoutExpired:
                result = {}
            except (IndexError, json.JSONDecodeError):
                # No result: the doer was ended (an agent stop) or failed
                # before its watch finished. The settle stays on disk and
                # resumes at the next start while it has time left.
                self.logger.warning(
                    f"PRODOPS Move settle of {jedi_task_id} returned no result; kept")
                return
        self._store_reassign_settle(operation_id, None)
        hours = round(REASSIGN_SETTLE_TIMEOUT / 3600, 1)
        if result.get('verified'):
            repaid = bool(result.get('attempts_repaid'))
            diagnostic = '' if repaid else (
                'the task moved but the attempt repayment failed: '
                f"{result.get('repay_diagnostic') or 'no detail'}")
            self._record_panda_operation_state(
                operation_id, 'verified',
                observed_status=str(result.get('observed_status') or ''),
                diagnostic=diagnostic,
                evidence={'observed_site': str(result.get('observed_site') or ''),
                          'attempts_repaid': repaid,
                          'repay_diagnostic': str(result.get('repay_diagnostic') or '')})
            summary = (f'remaining work moved to {site}; '
                       + ('attempts repaid' if repaid else 'attempts NOT repaid'))
            self.send_message('/topic/epictopic', {
                'msg_type': 'panda_task_operation_done',
                'operation_id': operation_id,
                'task_name': task_name, 'jedi_task_id': jedi_task_id,
                'operation': 'reassign', 'status': 'verified',
                'observed_status': str(result.get('observed_status') or ''),
                'ok': repaid, 'summary': summary})
            self._log_action(
                'panda_task_operation', t0, outcome='ok' if repaid else 'error',
                reason=diagnostic, subject_type='panda_task',
                subject_key=jedi_task_id,
                username=str(settle.get('created_by') or ''),
                sublevel='high', live_default=True,
                level=logging.INFO if repaid else logging.ERROR,
                operation='reassign', task_name=task_name, summary=summary,
                **move_sites,
                url=f'/panda/tasks/{jedi_task_id}/')
            return
        reason = (f'JEDI had not moved the task to {site} within {hours} h of the '
                  'Move; the attempts its kills cost were not repaid')
        self._record_panda_operation_state(
            operation_id, 'unverified', diagnostic=reason,
            observed_status=str(result.get('observed_status') or ''),
            evidence={'observed_site': str(result.get('observed_site') or '')})
        self._log_action(
            'panda_task_operation', t0, outcome='unverified', reason=reason,
            subject_type='panda_task', subject_key=jedi_task_id,
            username=str(settle.get('created_by') or ''),
            sublevel='high', live_default=True, level=logging.ERROR,
            operation='reassign', task_name=task_name,
            **move_sites,
            url=f'/panda/tasks/{jedi_task_id}/')

    def _settle_panda_bulk_item(self, message, item, status, *,
                                diagnostic='', observed_status='',
                                evidence=None):
        operation_id = str(item['operation_id'])
        self._record_panda_operation_state(
            operation_id, status, diagnostic=diagnostic,
            observed_status=observed_status, evidence=evidence or {})
        self.send_message('/topic/epictopic', {
            'msg_type': 'panda_task_operation_done',
            'batch_id': str(message.get('batch_id') or ''),
            'operation_id': operation_id,
            'task_name': str(item.get('task_name') or ''),
            'jedi_task_id': str(item['jedi_task_id']),
            'operation': str(message['operation']),
            'status': status,
            'observed_status': observed_status,
            'accepted': status in ('verified', 'unverified'),
            'ok': status == 'verified',
            'error': diagnostic if status != 'verified' else '',
        })

    def _handle_sync_epicprod_inventory(self, m):
        """Refresh one job/task inventory record on the worker pool."""
        if not (m.get("pandaid") or m.get("jeditaskid") or m.get("task_name")):
            self.logger.error(
                "PRODOPS sync_epicprod_inventory: need pandaid, jeditaskid, or task_name")
            return
        if m.get("pandaid"):
            key = f"pandaid:{m['pandaid']}"
            label = f"sync_epicprod_inventory pandaid={m['pandaid']}"
        elif m.get("jeditaskid"):
            key = f"jeditaskid:{m['jeditaskid']}"
            label = f"sync_epicprod_inventory jeditaskid={m['jeditaskid']}"
        else:
            key = f"task:{m['task_name']}"
            label = f"sync_epicprod_inventory task={m['task_name']}"
        self.run_in_background(
            self._do_sync_epicprod_inventory, m,
            dedup_key=f"sync_inventory:{key}",
            label=label)

    def _do_sync_epicprod_inventory(self, m):
        cmd = [sys.executable, str(MANAGE_PY), "sync_epicprod_inventory"]
        if m.get("pandaid"):
            cmd += ["--pandaid", str(m["pandaid"])]
        elif m.get("jeditaskid"):
            cmd += ["--jeditaskid", str(m["jeditaskid"])]
        else:
            cmd += ["--prod-task", str(m["task_name"])]
        self.logger.info(f"PRODOPS sync_epicprod_inventory: {' '.join(cmd)}")
        if m.get('pandaid'):
            subj_type, subj_key = 'panda_job', str(m['pandaid'])
        elif m.get('jeditaskid'):
            subj_type, subj_key = 'panda_task', str(m['jeditaskid'])
        else:
            subj_type, subj_key = 'campaign_task', str(m['task_name'])
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=INVENTORY_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f"timed out after {INVENTORY_TIMEOUT}s"
            self.logger.error(f"PRODOPS sync_epicprod_inventory TIMEOUT: {reason}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'epicprod_inventory_ready', 'ok': False,
                'pandaid': m.get('pandaid'), 'jeditaskid': m.get('jeditaskid'),
                'task_name': m.get('task_name'), 'error': reason})
            self._log_action('inventory_sync', t0, outcome='timeout',
                             reason=reason,
                             subject_type=subj_type, subject_key=subj_key,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  sync-epicprod-inventory: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  sync-epicprod-inventory: {line}")
        ok = p.returncode == 0
        reason = ''
        if not ok:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS sync_epicprod_inventory FAILED rc={p.returncode}")
        else:
            self.logger.info("PRODOPS sync_epicprod_inventory done")
        self.send_message('/topic/epictopic', {
            'msg_type': 'epicprod_inventory_ready', 'ok': ok,
            'pandaid': m.get('pandaid'), 'jeditaskid': m.get('jeditaskid'),
            'task_name': m.get('task_name'), 'error': reason})
        self._log_action('inventory_sync', t0,
                         outcome='ok' if ok else 'error',
                         reason=reason,
                         subject_type=subj_type, subject_key=subj_key,
                         level=logging.INFO if ok else logging.ERROR)

    def _handle_refresh_system_status(self, m):
        """Refresh cached system status rows through the shared doer.

        The dedup key carries the selection: a targeted single-check
        retry must never be swallowed because the periodic full refresh
        happens to be running."""
        selected = m.get("selected") or m.get("only") or []
        if isinstance(selected, str):
            selected = [selected]
        dedup = ",".join(sorted(str(name) for name in selected)) or "all"
        self.run_in_background(
            self._do_refresh_system_status, m,
            dedup_key=f"refresh_system_status:{dedup}",
            label="refresh_system_status")

    def _do_refresh_system_status(self, m):
        cmd = [
            sys.executable, str(SYSTEM_STATUS_SCRIPT),
            "--source", str(m.get("source") or "ops_agent"),
        ]
        selected = m.get("selected") or m.get("only") or []
        if isinstance(selected, str):
            selected = [selected]
        for name in selected:
            cmd += ["--only", str(name)]
        # The self-scheduled refresh records as a cron run, so the channel
        # treats it as the automated maintenance pass it is
        # (live_notices.MAINTENANCE) and its failures stay off epicprod-live;
        # a refresh someone asked for records no user and still reaches it.
        source = str(m.get('source') or 'ops_agent')
        username = 'five_minutely_cron' if source == 'ops_agent_periodic' else ''
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SYSTEM_STATUS_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f"timed out after {SYSTEM_STATUS_TIMEOUT}s"
            self.logger.error(f"PRODOPS refresh_system_status TIMEOUT: {reason}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'system_status_ready', 'ok': False, 'error': reason})
            self._log_action('system_status_refresh', t0, outcome='timeout',
                             reason=reason, username=username,
                             level=logging.ERROR, source=source)
            return
        ok = p.returncode == 0
        reason = ''
        if not ok:
            # The subprocess output is diagnostic detail; it enters the
            # durable log only when the refresh failed. Routine five-minute
            # refresh chatter stays out (material-only logging).
            for line in (p.stdout or "").splitlines():
                self.logger.info(f"  refresh-system-status: {line}")
            for line in (p.stderr or "").splitlines():
                self.logger.info(f"  refresh-system-status: {line}")
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS refresh_system_status FAILED rc={p.returncode}")
        self.send_message('/topic/epictopic', {
            'msg_type': 'system_status_ready', 'ok': ok, 'error': reason})
        self._log_action('system_status_refresh', t0,
                         outcome='ok' if ok else 'error',
                         reason=reason, username=username,
                         level=logging.INFO if ok else logging.ERROR,
                         source=source)

    def _system_status_periodic_loop(self):
        """Keep cached system knowledge fresh without page-load probes."""
        if SYSTEM_STATUS_INTERVAL <= 0:
            self.logger.info("PRODOPS periodic system status refresh disabled")
            return
        time.sleep(max(SYSTEM_STATUS_INITIAL_DELAY, 0))
        while True:
            # Self-scheduled work stops at the stop signal, or the drain it
            # feeds never empties; see _snapper_capture_periodic_loop.
            if self._stopping:
                return
            self.run_in_background(
                self._do_refresh_system_status,
                {'source': 'ops_agent_periodic'},
                dedup_key="refresh_system_status",
                label="refresh_system_status periodic")
            time.sleep(SYSTEM_STATUS_INTERVAL)

    def _handle_capture_system_snap(self, m):
        """Request manual capture through the privileged operations queue."""
        scope = str(m.get('scope') or 'all')
        if scope not in {'testbed', 'epicprod', 'all'}:
            raise ValueError(f"invalid Snapper scope {scope!r}")
        request = dict(m, scope=scope, manual=True,
                       source=str(m.get('source') or 'ops_agent_manual'),
                       requested_at=datetime.now(timezone.utc).isoformat())
        self.run_in_background(
            self._do_snapper_capture, request,
            dedup_key=f"snapper_capture_manual_{scope}",
            label=f"capture_system_snap {scope}", queue=SNAPPER_QUEUE)

    def _do_snapper_capture(self, m):
        scope = str(m.get('scope') or 'all')
        manual = bool(m.get('manual', False))
        cmd = [sys.executable, str(SNAPPER_CAPTURE_SCRIPT), '--scope', scope]
        requested_at = str(
            m.get('requested_at') or datetime.now(timezone.utc).isoformat())
        cmd += ['--requested-at', requested_at]
        if manual:
            cmd.append('--manual')
        # Routine scheduled invocations stay out of the durable log;
        # material results, failures, and manual requests are logged below.
        if manual:
            self.logger.info(f"PRODOPS capture_system_snap: {' '.join(cmd)}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SNAPPER_CAPTURE_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f"timed out after {SNAPPER_CAPTURE_TIMEOUT}s"
            self.logger.error(f"PRODOPS capture_system_snap TIMEOUT: {reason}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'snapper_capture_ready', 'ok': False,
                'scope': scope, 'manual': manual, 'error': reason})
            self._log_action(
                'snapper_capture', t0, outcome='timeout', reason=reason,
                level=logging.ERROR, scope=scope, manual=manual)
            return
        ok = p.returncode == 0
        if not ok:
            for line in (p.stderr or '').splitlines():
                self.logger.info(f"  capture-system-snap: {line}")
        try:
            results = json.loads(p.stdout or '[]')
        except json.JSONDecodeError:
            results = []
        failed_errors = [
            str(item.get('error'))
            for item in results
            if item.get('outcome') == 'failed' and item.get('error')
        ]
        reason = '' if ok else (
            failed_errors[0] if failed_errors else self._derive_reason(p))
        captures = sum(1 for item in results
                       if item.get('outcome') == 'snap')
        quiet = sum(1 for item in results
                    if item.get('outcome') == 'quiet')
        # Quiet and duplicate evaluations are routine; only material
        # outcomes, manual requests, and failures reach the log.
        if manual or not ok or captures:
            if results:
                summary = ', '.join(
                    f"{item.get('scope')}={item.get('outcome')}"
                    for item in results)
                self.logger.info(
                    f"PRODOPS capture_system_snap results: {summary}")
            elif p.stdout:
                self.logger.info(
                    f"PRODOPS capture_system_snap output: "
                    f"{p.stdout.strip()[:1000]}")
        executor = self._bg_executor
        retiring = (
            executor is not None and getattr(executor, '_shutdown', False))
        if not ok and retiring:
            self.logger.info(
                "PRODOPS capture_system_snap stopped during agent shutdown; "
                "leaving the next opportunity to the replacement agent")
            return
        if not ok:
            self.logger.error(
                f"PRODOPS capture_system_snap FAILED rc={p.returncode}")
        # Periodic quiet/duplicate evaluations stay in the bounded cursor and
        # service journal. Only material captures, failures, and manual results
        # enter the topic and durable action stream.
        if manual or not ok or captures:
            self.send_message('/topic/epictopic', {
                'msg_type': 'snapper_capture_ready', 'ok': ok,
                'scope': scope, 'manual': manual, 'error': reason,
                'results': results})
            self._log_action(
                'snapper_capture', t0,
                outcome='ok' if ok else 'error', reason=reason,
                level=logging.INFO if ok else logging.ERROR,
                username=str(m.get('created_by') or m.get('username') or ''),
                scope=scope, manual=manual,
                captures=captures, quiet=quiet)

    def _snapper_capture_periodic_loop(self):
        """Invoke capture once at each aligned opportunity boundary.

        The subprocess owns the capture decision (SysConfig opportunity
        and baseline per scope); this loop only wakes just after each
        wall-clock multiple of the opportunity interval — never a faster
        poll that launches duplicate evaluations inside one opportunity.
        """
        if SNAPPER_OPPORTUNITY_SECONDS <= 0:
            self.logger.info("PRODOPS periodic Snapper capture disabled")
            return
        time.sleep(max(SNAPPER_SCHEDULER_INITIAL_DELAY, 0))
        while True:
            # Stop scheduling the moment a stop signal arrives, not when the
            # pool closes. BaseAgent's drain waits for in-flight work to reach
            # zero with the queue still consumed, and closes the pool only
            # afterwards, so a scheduler that waits for `_shutdown` keeps
            # feeding the drain it is meant to be retiring from and the agent
            # can never finish stopping (2026-09-07: a deploy left the agent
            # deactivating on a 30-second capture period, against a systemd
            # stop timeout of an hour). Work arriving from outside is still
            # consumed and run during the drain, which is the point of it;
            # work the agent generates for itself is not.
            if self._stopping:
                return
            executor = self._bg_executor
            if executor is not None and getattr(executor, '_shutdown', False):
                return
            now = time.time()
            boundary = (int(now // SNAPPER_OPPORTUNITY_SECONDS) + 1) \
                * SNAPPER_OPPORTUNITY_SECONDS
            # Wake one second past the boundary so the capture subprocess
            # sees the opportunity as due, not pending.
            time.sleep(max(boundary + 1.0 - now, 0.05))
            if self._stopping:
                return
            executor = self._bg_executor
            if executor is not None and getattr(executor, '_shutdown', False):
                return
            # Its own pool: on the default one the capture waited behind
            # submissions and Moves that hold all four workers for minutes,
            # and each opportunity it missed is a coverage gap in the record
            # (2026-10-26 16:57:34 to 17:00:05 ET: two submissions, four
            # Moves and a node-measure ingest; the floor's trends then broke
            # for half an hour at every quarter-hour edge such a gap held).
            self.run_in_background(
                self._do_snapper_capture,
                {'scope': 'all', 'manual': False,
                 'source': 'ops_agent_periodic',
                 'requested_at': datetime.now(timezone.utc).isoformat()},
                dedup_key="snapper_capture_periodic",
                label="capture_system_snap periodic", queue=SNAPPER_QUEUE)

    def _handle_association_sweep(self, m):
        """Batch-associate recent PanDA tasks with PCS campaign tasks."""
        self.run_in_background(
            self._do_association_sweep, m,
            dedup_key="association_sweep", label="association_sweep")

    def _do_association_sweep(self, m):
        """Run the sweep_panda_associations management command. No SSE push —
        nothing in the browser waits on this; the action stream carries the
        outcome, counts, and duration."""
        days = int(m.get('days') or ASSOCIATION_SWEEP_DAYS)
        cmd = [sys.executable, str(MANAGE_PY), "sweep_panda_associations",
               "--days", str(days)]
        self.logger.info(f"PRODOPS association_sweep: days={days}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ASSOCIATION_SWEEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS association_sweep TIMEOUT after {ASSOCIATION_SWEEP_TIMEOUT}s")
            self._log_action('association_sweep', t0, outcome='timeout',
                             reason=f'timed out after {ASSOCIATION_SWEEP_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR, days=days)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  sweep-panda-associations: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  sweep-panda-associations: {line}")
        summary = (p.stdout or "").strip().splitlines()
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS association_sweep FAILED rc={p.returncode}")
            self._log_action('association_sweep', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR, days=days)
        else:
            self.logger.info("PRODOPS association_sweep done")
            self._log_action('association_sweep', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, days=days,
                             summary=(summary[-1] if summary else ''))

    def _handle_questionnaire_import(self, m):
        """Import new production-request form responses (nightly sweep mode:
        CSV URL from SysConfig 'questionnaire_csv_url')."""
        self.run_in_background(
            self._do_questionnaire_import, m,
            dedup_key="questionnaire_import", label="questionnaire_import")

    def _do_questionnaire_import(self, m):
        created_by = str(m.get('created_by') or 'questionnaire_import')
        cmd = [sys.executable, str(QUESTIONNAIRE_IMPORT_SCRIPT),
               "--from-sysconfig", "--created-by", created_by]
        self.logger.info("PRODOPS questionnaire_import: importing form responses")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=QUESTIONNAIRE_IMPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS questionnaire_import TIMEOUT after {QUESTIONNAIRE_IMPORT_TIMEOUT}s")
            self._log_action('questionnaire_import', t0, outcome='timeout',
                             reason=f'timed out after {QUESTIONNAIRE_IMPORT_TIMEOUT}s',
                             username=created_by, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  import-questionnaires: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  import-questionnaires: {line}")
        out = (p.stdout or "").strip()
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS questionnaire_import FAILED rc={p.returncode}")
            self._log_action('questionnaire_import', t0, outcome='error',
                             reason=reason,
                             username=created_by, sublevel='normal',
                             live_default=True, level=logging.ERROR)
        elif out.startswith('SKIPPED'):
            self.logger.info("PRODOPS questionnaire_import skipped (no URL configured)")
            self._log_action('questionnaire_import', t0, outcome='skipped',
                             username=created_by, message=out)
        else:
            self.logger.info("PRODOPS questionnaire_import done")
            self._log_action('questionnaire_import', t0,
                             username=created_by, sublevel='normal',
                             live_default=True,
                             summary=(out.splitlines()[-1] if out else ''))

    def _handle_questionnaire_automatch(self, m):
        """LLM-assisted matching of questionnaires to catalog tasks."""
        self.run_in_background(
            self._do_questionnaire_automatch, m,
            dedup_key="questionnaire_automatch", label="questionnaire_automatch")

    def _do_questionnaire_automatch(self, m):
        created_by = str(m.get('created_by') or 'automatch')
        cmd = [sys.executable, str(QUESTIONNAIRE_AUTOMATCH_SCRIPT),
               "--created-by", created_by]
        if m.get('all'):
            cmd.append("--all")
        self.logger.info("PRODOPS questionnaire_automatch: matching requests to tasks")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=QUESTIONNAIRE_AUTOMATCH_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS questionnaire_automatch TIMEOUT after {QUESTIONNAIRE_AUTOMATCH_TIMEOUT}s")
            self._log_action('questionnaire_automatch', t0, outcome='timeout',
                             reason=f'timed out after {QUESTIONNAIRE_AUTOMATCH_TIMEOUT}s',
                             username=created_by, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  match-questionnaires: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  match-questionnaires: {line}")
        out = (p.stdout or "").strip()
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS questionnaire_automatch FAILED rc={p.returncode}")
            self._log_action('questionnaire_automatch', t0, outcome='error',
                             reason=reason,
                             username=created_by, sublevel='normal',
                             live_default=True, level=logging.ERROR)
        else:
            self.logger.info("PRODOPS questionnaire_automatch done")
            # Recorded, not live: the run's one channel line is the script's
            # questionnaire_new_matches summary event.
            self._log_action('questionnaire_automatch', t0,
                             username=created_by, sublevel='normal',
                             live_default=False,
                             summary=(out.splitlines()[-1] if out else ''))

    def _handle_catalog_sync(self, m):
        """Nightly composite catalog sync: association sweep, Rucio snapshot,
        EVGEN assimilation, questionnaire match, progress refresh — in
        dependency order."""
        self.run_in_background(
            self._do_catalog_sync, m,
            dedup_key="catalog_sync", label="catalog_sync")

    def _do_catalog_sync(self, m):
        """Run the sync steps sequentially. Each step logs its own action
        record with outcome and duration; this logs the chain summary — the
        catalog-freshness timestamp the alarm system watches."""
        created_by = str(m.get('created_by') or 'catalog_sync')
        t0 = time.monotonic()
        steps = [
            ('credential_expiry_check', self._do_credential_expiry_check),
            ('credential_ping_propose', self._do_credential_ping_propose),
            ('certificate_ping_propose', self._do_certificate_ping_propose),
            ('panda_sandbox_keepalive', self._do_panda_sandbox_keepalive),
            # Early, and before anything that talks to Rucio: the source
            # expires, so a stall later in the chain must not cost a day of
            # batch-layer evidence.
            ('batch_log_capture', self._do_batch_log_capture),
            ('batch_log_learn', self._do_batch_log_learn),
            # Before the first Rucio step: a catalog stall must not cost the
            # day's crash record (SEGFAULT_DIAGNOSIS.md, Inventory builder).
            ('segfault_inventory', self._do_segfault_inventory),
            ('segfault_dig', self._do_segfault_dig_auto),
            ('segfault_study', self._do_segfault_study_auto),
            ('segfault_notice', self._do_segfault_notice),
            ('epic_prod_past_import', self._do_epic_prod_past_import),
            ('questionnaire_import', self._do_questionnaire_import),
            ('association_sweep', self._do_association_sweep),
            ('rucio_snapshot_update', self._do_rucio_snapshot_update),
            ('rucio_arrivals_sweep', self._do_rucio_arrivals_sweep),
            ('evgen_rucio_update', self._do_evgen_rucio_update),
            ('dataset_definitions_sweep', self._do_dataset_definitions_sweep),
            # Retired from the nightly 2026-08-19: request ingest moves to
            # the internal request form, so the LLM automatch of legacy
            # Google-form questionnaires no longer earns a nightly sweep.
            # The handler remains directly invokable.
            # ('questionnaire_automatch', self._do_questionnaire_automatch),
            ('questionnaire_match_update', self._do_questionnaire_match_update),
            ('campaign_progress_refresh', self._do_campaign_progress_refresh),
            # Before the delivered record is built, so a sample made again is
            # counted by its new files alone from that build on.
            ('earlier_tries', self._do_earlier_tries),
            ('file_events_measure', self._do_file_events_measure),
            ('delivery_daily_rebuild', self._do_delivery_daily_rebuild),
            ('request_sizes_build', self._do_request_sizes_build),
            ('campaign_config_propose', self._do_campaign_config_propose),
        ]
        # The marker the deploy script checks: a deploy restarts this agent
        # and would end the chain mid-step (deploy-swf-monitor.sh, CHAIN_MARKER).
        self._chain_marker(step='starting')
        try:
            failed, retried, raised = self._run_sync_chain(
                steps, dict(m, created_by=created_by))
        finally:
            self._chain_marker(clear=True)
        failed_names = [name for name, _ in failed]
        self._log_action(
            'catalog_sync', t0,
            outcome='ok' if not failed else 'error',
            reason=('; '.join(f'{name}: {why}' for name, why in failed)
                    if failed else ''),
            username=created_by,
            sublevel='high', live_default=True,
            level=logging.INFO if not failed else logging.ERROR,
            summary=(f'all {len(steps)} sync steps completed'
                     if not failed else
                     f'{len(steps) - len(failed)} of {len(steps)} sync steps '
                     f'completed; failed: {", ".join(failed_names)}'),
            steps=len(steps), failed=failed_names, retried=retried,
            raised=raised)

    def _chain_marker(self, step='', clear=False):
        """Keep CHAIN_MARKER while the catalog_sync chain runs: this pid, the
        chain's start and its current step, which the deploy script reads to
        refuse a restart mid-chain. Written atomically; a failure to write or
        clear is logged, never raised, since the chain matters more."""
        try:
            if clear:
                CHAIN_MARKER.unlink(missing_ok=True)
                self._chain_started = None
                return
            if not getattr(self, '_chain_started', None):
                self._chain_started = datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
            CHAIN_MARKER.parent.mkdir(parents=True, exist_ok=True)
            tmp = CHAIN_MARKER.with_suffix('.tmp')
            tmp.write_text(f"pid={os.getpid()}\nstarted={self._chain_started}\nstep={step}\n")
            os.replace(tmp, CHAIN_MARKER)
        except OSError as e:
            self.logger.warning(f"PRODOPS catalog_sync: chain marker {CHAIN_MARKER}: {e}")

    def _run_sync_chain(self, steps, msg):
        """Run the chain's steps in order. A step's outcome is the action
        record it logged last; a step that raises is an error. The first
        step to fail on a JLab Rucio authentication stall is run once more
        after RUCIO_STALL_RETRY_WAIT, one wait per chain; later steps that
        still find the catalog unresponsive fail without waiting. Returns
        ([(step, why)...] failed, [step...] retried, [step...] raised)."""
        failed, retried, raised = [], [], []
        stall_waited = False
        for name, step in steps:
            self._chain_marker(step=name)
            outcome, reason = self._run_sync_step(name, step, msg, raised)
            if (outcome not in ('ok', 'warning', 'skipped') and not stall_waited
                    and any(mark in reason for mark in RUCIO_STALL_MARKS)):
                stall_waited = True
                self.logger.warning(
                    f"PRODOPS catalog_sync: {name} hit a JLab Rucio stall "
                    f"({reason}); waiting {RUCIO_STALL_RETRY_WAIT}s and "
                    f"running it once more")
                time.sleep(RUCIO_STALL_RETRY_WAIT)
                retried.append(name)
                outcome, reason = self._run_sync_step(name, step, msg, raised)
            if outcome not in ('ok', 'warning', 'skipped'):
                failed.append((name, f'{outcome}' + (f' ({reason})' if reason else '')))
        return failed, retried, raised

    def _run_sync_step(self, name, step, msg, raised):
        """One chain step; returns (outcome, reason) from the action record
        the step logged last, or ('error', ...) when it raised."""
        self._last_action = {}
        try:
            step(msg)
        except Exception as e:
            raised.append(name)
            self.logger.error(f"PRODOPS catalog_sync step {name} raised: {e}")
            return 'error', f'raised: {str(e)[:200]}'
        last = self._last_action or {}
        return str(last.get('outcome') or 'ok'), str(last.get('reason') or '')[:200]

    def _handle_panda_sandbox_keepalive(self, m):
        """Keep retryable tasks' sandbox tarballs alive in the PanDA server
        cache; normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_panda_sandbox_keepalive, m,
            dedup_key="panda_sandbox_keepalive",
            label="panda_sandbox_keepalive")

    def _do_panda_sandbox_keepalive(self, m):
        """Touch the sandbox tarball of every task worth keeping retryable
        (catalog_sync chain step): the server's 7-day cache purge is
        modification-time based, and touch_cache_file resets the clock. A
        tarball already purged marks its tasks as not natively retryable —
        that is reported, not fatal."""
        cmd = [sys.executable, str(SANDBOX_KEEPALIVE_SCRIPT)]
        self.logger.info("PRODOPS panda_sandbox_keepalive: touching sandboxes")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SANDBOX_KEEPALIVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS panda_sandbox_keepalive TIMEOUT after "
                f"{SANDBOX_KEEPALIVE_TIMEOUT}s")
            self._log_action('panda_sandbox_keepalive', t0, outcome='timeout',
                             reason=f'timed out after {SANDBOX_KEEPALIVE_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  panda-sandbox-keepalive: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  panda-sandbox-keepalive: {line}")
        summary = {}
        try:
            summary = json.loads((p.stdout or '').strip().splitlines()[-1])
        except Exception:
            pass
        counts = {k: summary.get(k) for k in
                  ('candidates', 'tarballs', 'touched')}
        missing = summary.get('missing') or []
        if p.returncode != 0:
            self.logger.error(
                f"PRODOPS panda_sandbox_keepalive FAILED rc={p.returncode}")
            self._log_action('panda_sandbox_keepalive', t0, outcome='error',
                             reason=self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR, **counts)
        elif missing:
            tasks = sorted({t for rec in missing for t in rec.get('tasks', [])})
            summary = (f"{counts.get('touched') or 0} tarball(s) touched; "
                       f"{len(missing)} already absent for {len(tasks)} "
                       "task(s)")
            self.logger.info(
                f"PRODOPS panda_sandbox_keepalive done: {summary}")
            self._log_action('panda_sandbox_keepalive', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=summary,
                             missing_task_count=len(tasks),
                             missing_tarballs=len(missing),
                             missing_tasks=tasks, **counts)
        else:
            self.logger.info("PRODOPS panda_sandbox_keepalive done")
            self._log_action('panda_sandbox_keepalive', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False, **counts)

    def _do_credential_expiry_check(self, m):
        """Nightly credential-expiry check (catalog_sync chain step): runs
        the swf_epicprod checker over the PanDA OIDC token, the BNL Rucio
        proxy and the JLab token. A credential expired, missing, or unverifiable raises the
        record to the live stream — automation that dies with a credential
        must not die silently. A credential merely inside the warning
        window does not: the credential proposer's ping carries that date
        (PINGS.md), and a second live line would say it twice."""
        t0 = time.monotonic()
        cmd = [sys.executable, '-m', 'swf_epicprod.credential_check']
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            self._log_action('credential_expiry_check', t0, outcome='timeout',
                             reason='timed out after 60s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        summary = {}
        try:
            summary = json.loads((p.stdout or '').strip().splitlines()[-1])
        except Exception:
            pass
        creds = summary.get('credentials', [])
        # The days map is what the front's credential gate reads: the
        # credentials that expire, without the JLab token.
        from swf_epicprod.credential_check import gate_days
        days = gate_days(creds)
        reason = '; '.join(
            f"{c['credential']}: {c['status']}"
            + (f" ({c['days_left']}d left)" if 'days_left' in c else '')
            for c in creds if c.get('status') != 'ok')
        if p.returncode == 0:
            self._log_action('credential_expiry_check', t0,
                             username=str(m.get('created_by') or ''),
                             days_left=days)
        elif p.returncode == 3:
            # An expiry inside the window is the ping's to carry; only a
            # credential the check cannot vouch for at all stays live.
            unvouched = [c for c in creds
                         if c.get('status') not in ('ok', 'expiring')]
            self._log_action('credential_expiry_check', t0, outcome='warning',
                             reason=reason or 'credential inside warning window',
                             username=str(m.get('created_by') or ''),
                             sublevel='high' if unvouched else 'low',
                             live_default=bool(unvouched),
                             level=logging.WARNING, days_left=days)
        else:
            self._log_action('credential_expiry_check', t0, outcome='error',
                             reason=reason or self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR, days_left=days)

    def _handle_dataset_definitions_sweep(self, m):
        """The definitions sweep on demand, off the receiver thread: the PC
        ingest page's Update definitions button. The clone is pulled first,
        so the click reflects the repository as it stands, then the same
        sweep the nightly chain runs; the page is told by
        definitions_sweep_ready (swf-epicprod docs/PCS_INGEST.md)."""
        self.run_in_background(
            self._do_dataset_definitions_sweep_on_demand, m,
            dedup_key="dataset_definitions_sweep", label="dataset_definitions_sweep")

    def _do_dataset_definitions_sweep_on_demand(self, m):
        repo = os.environ.get('SWF_DATASETS_REPO_DIR',
                              '/data/wenauseic/github/simulation_campaign_datasets')
        pulled = ''
        try:
            p = subprocess.run(['git', '-C', repo, 'pull', '--ff-only', '-q', 'origin'],
                               capture_output=True, text=True, timeout=180)
            if p.returncode != 0:
                pulled = f'pull failed: {(p.stderr or p.stdout).strip()[-200:]}'
                self.logger.error(f"PRODOPS dataset_definitions_sweep: {pulled}")
        except subprocess.TimeoutExpired:
            pulled = 'pull timed out after 180s'
            self.logger.error(f"PRODOPS dataset_definitions_sweep: {pulled}")
        ok = self._do_dataset_definitions_sweep(m)
        self.send_message('/topic/epictopic', {
            'msg_type': 'definitions_sweep_ready', 'ok': bool(ok),
            'pull': pulled or 'pulled',
            'created_by': str(m.get('created_by') or '')})

    def _do_dataset_definitions_sweep(self, m):
        """Assimilate the simulation_campaign_datasets definitions
        (catalog_sync chain step, and the on-demand handler above):
        inventory, CI cost model, background configs, and the
        defined/requested/registered completeness populations. Runs after
        the EVGEN Rucio assimilation, whose snapshot it matches against.
        Returns True on success."""
        t0 = time.monotonic()
        cmd = [sys.executable, '-m', 'pcs.definitions_sweep', '--apply',
               '--created-by', str(m.get('created_by') or 'prodops_agent')]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=900)
        except subprocess.TimeoutExpired:
            self._log_action('dataset_definitions_sweep', t0,
                             outcome='timeout',
                             reason='timed out after 900s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
            return False
        summary = {}
        try:
            summary = json.loads((p.stdout or '').strip().splitlines()[-1])
        except Exception:
            pass
        counts = {k: summary.get(k) for k in
                  ('definitions', 'with_cost', 'cost_absent',
                   'datasets_matched', 'applied')}
        counts['sweep_errors'] = len(summary.get('errors') or [])
        counts.update(summary.get('populations') or {})
        if p.returncode != 0:
            self._log_action('dataset_definitions_sweep', t0, outcome='error',
                             reason=self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR, **counts)
            return False
        self._log_action('dataset_definitions_sweep', t0,
                         username=str(m.get('created_by') or ''),
                         **counts)
        return True

    def _handle_rucio_snapshot_update(self, m):
        """Refresh the JLab Rucio snapshot + rematch outputs, off the receiver
        thread — the doer makes a live JLab fetch and matches every task, far
        too slow for the web request (which is why it moved here). Deduped to one
        refresh at a time; it scans the whole current/last campaign."""
        self.run_in_background(
            self._do_rucio_snapshot_update, m,
            dedup_key="rucio_snapshot_update", label="rucio_snapshot_update")

    def _do_rucio_snapshot_update(self, m):
        """Run the snapshot-refresh doer; push completion on success AND failure
        so the catalog never hangs on 'Updating…'. See docs/SSE_PUSH.md."""
        cmd = [sys.executable, str(RUCIO_SNAPSHOT_SCRIPT)]
        self.logger.info("PRODOPS rucio_snapshot_update: refreshing current/last snapshot")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=RUCIO_SNAPSHOT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS rucio_snapshot_update TIMEOUT after {RUCIO_SNAPSHOT_TIMEOUT}s")
            self.send_message('/topic/epictopic', {
                'msg_type': 'rucio_snapshot_ready', 'ok': False,
                'error': f'timed out after {RUCIO_SNAPSHOT_TIMEOUT}s'})
            self._log_action('rucio_sweep', t0, outcome='timeout',
                             reason=f'timed out after {RUCIO_SNAPSHOT_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  rucio-snapshot-update: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  rucio-snapshot-update: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS rucio_snapshot_update FAILED rc={p.returncode}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'rucio_snapshot_ready', 'ok': False, 'error': reason})
            self._log_action('rucio_sweep', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
        else:
            self.logger.info("PRODOPS rucio_snapshot_update done")
            self.send_message('/topic/epictopic', {
                'msg_type': 'rucio_snapshot_ready', 'ok': True})
            self._log_action('rucio_sweep', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             summary='produced-output Rucio snapshot '
                                     'refreshed and rematched onto tasks')

    def _handle_rucio_arrivals_sweep(self, m):
        """Run the clockwork arrivals sweep off the receiver thread —
        normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_rucio_arrivals_sweep, m,
            dedup_key="rucio_arrivals_sweep", label="rucio_arrivals_sweep")

    def _do_rucio_arrivals_sweep(self, m):
        """Detect new files landed in JLab Rucio since the last sweep and
        record per-campaign arrivals (the derived 'producing' signal). The
        service emits the live rucio_arrivals event when anything arrived;
        this logs the step itself."""
        cmd = [sys.executable, str(RUCIO_ARRIVALS_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info("PRODOPS rucio_arrivals_sweep: querying new files")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=RUCIO_ARRIVALS_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS rucio_arrivals_sweep TIMEOUT after {RUCIO_ARRIVALS_TIMEOUT}s")
            self._log_action('rucio_arrivals_sweep', t0, outcome='timeout',
                             reason=f'timed out after {RUCIO_ARRIVALS_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  rucio-arrivals-sweep: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  rucio-arrivals-sweep: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS rucio_arrivals_sweep FAILED rc={p.returncode}")
            self._log_action('rucio_arrivals_sweep', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS rucio_arrivals_sweep done")
            self._log_action('rucio_arrivals_sweep', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=((p.stdout or '').splitlines() or [''])[0])

    def _handle_file_events_measure(self, m):
        """Run the per-file event measurement off the receiver thread —
        normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_file_events_measure, m,
            dedup_key="file_events_measure", label="file_events_measure")

    def _do_file_events_measure(self, m):
        """Measure events for newly delivered files (disk replicas only,
        never tape): anchor each new byte-size class with one xrootd
        read, fill members at the anchored rate; the daily delivery
        record joins the store at build time."""
        cmd = [sys.executable, str(FILE_EVENTS_SCRIPT)]
        self.logger.info("PRODOPS file_events_measure: measuring new files")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=FILE_EVENTS_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS file_events_measure TIMEOUT after {FILE_EVENTS_TIMEOUT}s")
            self._log_action('file_events_measure', t0, outcome='timeout',
                             reason=f'timed out after {FILE_EVENTS_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  measure-file-events: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  measure-file-events: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS file_events_measure FAILED rc={p.returncode}")
            self._log_action('file_events_measure', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS file_events_measure done")
            self._log_action('file_events_measure', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=((p.stdout or '').splitlines() or [''])[-1])

    def _handle_log_grant(self, m):
        """Sign a log upload grant off the receiver thread. Deduped per job:
        a pilot polls the endpoint while the grant is signed."""
        missing = [k for k in ("pandaid", "lfn", "site", "dataset") if not m.get(k)]
        if missing:
            self.logger.error(f"PRODOPS log_grant: missing fields {missing}")
            return
        self.run_in_background(
            self._do_log_grant, m,
            dedup_key=f"log_grant:{m['pandaid']}",
            label=f"log_grant pandaid={m['pandaid']}")

    def _do_log_grant(self, m):
        """A presigned POST for one job's log in the stage-out bucket, for a
        pilot whose log transfer failed (swf-epicprod
        docs/LOG_STAGEOUT_FALLBACK.md). The endpoint checked the job against
        the PanDA record and serves the grant from the shared cache."""
        cmd = [sys.executable, str(LOG_GRANT_SCRIPT),
               "--pandaid", str(m["pandaid"]), "--lfn", str(m["lfn"]),
               "--site", str(m["site"]), "--dataset", str(m["dataset"])]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=LOG_GRANT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS log_grant TIMEOUT after {LOG_GRANT_TIMEOUT}s pandaid={m['pandaid']}")
            self._log_action('log_grant', t0, outcome='timeout',
                             reason=f'timed out after {LOG_GRANT_TIMEOUT}s',
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             sublevel='normal', level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  log-grant: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS log_grant FAILED rc={p.returncode} pandaid={m['pandaid']}")
            self._log_action('log_grant', t0, outcome='error', reason=reason,
                             subject_type='panda_job', subject_key=str(m['pandaid']),
                             sublevel='normal', level=logging.ERROR)
            return
        self._log_action('log_grant', t0, subject_type='panda_job',
                         subject_key=str(m['pandaid']), sublevel='low', live_default=False,
                         site=str(m['site']))

    def _handle_log_rescue(self, m):
        """Move held logs to their datasets off the receiver thread — hourly,
        also directly invokable."""
        self.run_in_background(
            self._do_log_rescue, m,
            dedup_key="log_rescue", label="log_rescue")

    def _do_log_rescue(self, m):
        """Put each log a pilot held in the stage-out bucket at its queue's
        log RSE and in its log dataset in BNL Rucio, before the bucket's
        seven-day expiry (swf-epicprod docs/LOG_STAGEOUT_FALLBACK.md)."""
        cmd = [sys.executable, str(LOG_RESCUE_SCRIPT)]
        if m.get('hours'):
            cmd += ['--hours', str(m['hours'])]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=LOG_RESCUE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS log_rescue TIMEOUT after {LOG_RESCUE_TIMEOUT}s")
            self._log_action('log_rescue', t0, outcome='timeout',
                             reason=f'timed out after {LOG_RESCUE_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='normal', level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  log-rescue: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        failed = summary.get('failed') or []
        if p.returncode != 0:
            self.logger.error(f"PRODOPS log_rescue FAILED rc={p.returncode}")
            self._log_action('log_rescue', t0, outcome='error',
                             reason=summary.get('error') or self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
            return
        self._log_action('log_rescue', t0, outcome='ok' if not failed else 'partial',
                         reason='; '.join(str(f) for f in failed[:3]),
                         username=str(m.get('created_by') or ''),
                         sublevel='low' if not failed else 'normal',
                         live_default=bool(failed),
                         held=int(summary.get('held') or 0),
                         moved=int(summary.get('done') or 0))

    def _handle_stash_drain(self, m):
        """Drain the failover stash off the receiver thread — hourly, also
        directly invokable."""
        self.run_in_background(
            self._do_stash_drain, m,
            dedup_key="stash_drain", label="stash_drain")

    def _do_stash_drain(self, m):
        """Catalogue what jobs stashed at BNL and bring it home when JLab
        answers. A stash that cannot be drained is a backlog, which is what
        it is for (swf-epicprod docs/RUCIO_FAILOVER_STASH.md)."""
        cmd = [sys.executable, str(STASH_DRAIN_SCRIPT)]
        if m.get('hours'):
            cmd += ['--hours', str(m['hours'])]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        self.logger.info("PRODOPS stash_drain: draining the failover stash")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=STASH_DRAIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS stash_drain TIMEOUT after {STASH_DRAIN_TIMEOUT}s")
            self._log_action('stash_drain', t0, outcome='timeout',
                             reason=f'timed out after {STASH_DRAIN_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  stash-drain: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        entries = int(summary.get('entries') or 0)
        failed = summary.get('failed') or []
        if p.returncode != 0:
            self.logger.error(f"PRODOPS stash_drain FAILED rc={p.returncode}")
            self._log_action('stash_drain', t0, outcome='error',
                             reason='; '.join(str(f) for f in failed[:3])
                                    or self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        self.logger.info(f"PRODOPS stash_drain done: {summary_line}")
        # A probe the storage or the catalog did not answer uses up no
        # attempt, so the pass says so here instead.
        unanswered = int(summary.get('unanswered') or 0)
        if unanswered:
            failed = failed + [f"{unanswered} unanswered, tried again next pass: "
                               f"{summary.get('unanswered_reason', '')}"]
        self._log_action(
            'stash_drain', t0,
            outcome='ok' if not failed else 'partial',
            reason='; '.join(str(f) for f in failed[:3]),
            username=str(m.get('created_by') or ''),
            # A stash with anything in it is worth seeing live: it means
            # jobs are meeting a catalog that will not take their output.
            sublevel='high' if entries else 'low',
            live_default=bool(entries),
            summary=(f"entries={entries} catalogued={summary.get('catalogued', 0)} "
                     f"missing={summary.get('missing_at_stash', 0)} "
                     f"moved={summary.get('moved', 0)} "
                     # The drain lists at most 50 names per key; its
                     # count is the deferred_count beside the list.
                     f"deferred={summary.get('deferred_count', len(summary.get('deferred') or []))} "
                     f"given_up={summary.get('given_up', 0)} "
                     f"jlab={summary.get('jlab_reachable')}"),
            moved=summary.get('moved', 0), home=summary.get('home') or [])

    def _handle_content_validate(self, m):
        """Reconcile samples against their datasets off the receiver thread —
        after the record is written, also directly invokable."""
        self.run_in_background(
            self._do_content_validate, m,
            dedup_key="content_validate", label="content_validate")

    def _do_content_validate(self, m):
        """What the dataset holds against what the record says was delivered,
        stored for pages to read. Proposes and never acts: nothing is
        detached and nothing is written to Rucio (swf-epicprod
        docs/EPICPROD_VALIDATION.md, Content validation)."""
        cmd = [sys.executable, str(CONTENT_VALIDATE_SCRIPT)]
        if m.get('task'):
            cmd += ['--task', str(m['task'])]
        if m.get('hours'):
            cmd += ['--hours', str(m['hours'])]
        self.logger.info("PRODOPS content_validate: reconciling samples")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CONTENT_VALIDATE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS content_validate TIMEOUT after {CONTENT_VALIDATE_TIMEOUT}s")
            self._log_action('content_validate', t0, outcome='timeout',
                             reason=f'timed out after {CONTENT_VALIDATE_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  content-validate: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        unsound = int(summary.get('unsound') or 0)
        unreadable = int(summary.get('unreadable') or 0)
        if p.returncode != 0:
            self.logger.error(f"PRODOPS content_validate FAILED rc={p.returncode}")
            self._log_action('content_validate', t0, outcome='error',
                             reason=self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info(f"PRODOPS content_validate done: {summary_line}")
        self._log_action(
            'content_validate', t0,
            outcome='ok' if not (unsound or unreadable) else 'partial',
            reason=(f'{unsound} dataset(s) not sound, {unreadable} unreadable'
                    if (unsound or unreadable) else ''),
            username=str(m.get('created_by') or ''),
            sublevel='low', live_default=bool(unsound),
            summary=(f"tasks={summary.get('tasks', 0)} "
                     f"datasets={summary.get('datasets', 0)} "
                     f"sound={summary.get('sound', 0)} unsound={unsound} "
                     f"events={summary.get('delivered_events', 0)}"))
        # The page that asked for one task's check holds an EventSource for
        # this; a scheduled pass over many tasks names no task.
        self.send_message('/topic/epictopic', {
            'msg_type': 'content_validated',
            'task_name': str(m.get('task') or ''),
            'datasets': summary.get('datasets', 0),
            'unsound': unsound})

    def _handle_content_accept(self, m):
        """Accept one dataset's content off the receiver thread: the
        operator's action from the compose page (swf-epicprod
        docs/EPICPROD_VALIDATION.md, Content validation)."""
        task_name = m.get('task_name') or m.get('task')
        dataset = m.get('dataset')
        if not task_name or not dataset:
            self.logger.error("PRODOPS content_accept: task_name and dataset are required")
            return
        self.run_in_background(
            self._do_content_accept, m,
            dedup_key=f"content_accept:{dataset}", label=f"content_accept {task_name}")

    def _do_content_accept(self, m):
        """Detach what does not belong, affirm the record, count the recorded
        events — through the doer, which reconciles live before it acts and
        refuses the cases that are a person's to decide. Every outcome
        reaches the waiting page over the SSE relay."""
        task_name = str(m.get('task_name') or m.get('task'))
        dataset = str(m.get('dataset'))
        # The record write is owner-gated, so it is made as the task's owner;
        # the operator who accepted is recorded as such on the acceptance.
        owner = str(m.get('owner') or '')
        requested_by = str(m.get('requested_by') or m.get('created_by') or owner)
        cmd = [sys.executable, str(CONTENT_ACCEPT_SCRIPT),
               '--task', task_name, '--dataset', dataset]
        if owner:
            cmd += ['--owner', owner]
        if requested_by:
            cmd += ['--requested-by', requested_by]
        self.logger.info(f"PRODOPS content_accept: {task_name} {dataset}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CONTENT_ACCEPT_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f'timed out after {CONTENT_ACCEPT_TIMEOUT}s'
            self.logger.error(f"PRODOPS content_accept TIMEOUT: {task_name} {dataset}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'content_accept_failed', 'task_name': task_name,
                'dataset': dataset, 'reason': reason})
            self._log_action('content_accept', t0, outcome='timeout', reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=requested_by, sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  content-accept: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        if p.returncode != 0:
            reason = (summary.get('error')
                      or '; '.join(summary.get('refusals') or [])
                      or self._derive_reason(p))
            outcome = 'refused' if p.returncode == 3 else 'error'
            self.logger.error(f"PRODOPS content_accept {outcome} rc={p.returncode}: {reason}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'content_accept_failed', 'task_name': task_name,
                'dataset': dataset, 'reason': reason, 'refused': p.returncode == 3,
                'detached': summary.get('detached') or []})
            self._log_action('content_accept', t0, outcome='error', reason=reason,
                             subject_type='campaign_task', subject_key=task_name,
                             username=requested_by, sublevel='normal', live_default=True,
                             level=logging.ERROR, dataset=dataset)
            return
        detached = len(summary.get('detached') or [])
        self.logger.info(
            f"PRODOPS content_accept done: {task_name} {dataset} "
            f"{summary.get('affirmed', 0)} affirmed, {detached} detached, "
            f"{summary.get('delivered_events', 0)} events")
        self.send_message('/topic/epictopic', {
            'msg_type': 'content_accepted', 'task_name': task_name,
            'dataset': dataset, 'delivered_events': summary.get('delivered_events', 0),
            'affirmed': summary.get('affirmed', 0), 'detached': detached})
        self._log_action(
            'content_accept', t0, outcome='ok',
            subject_type='campaign_task', subject_key=task_name,
            username=requested_by, sublevel='normal', live_default=True,
            summary=(f"dataset={dataset} affirmed={summary.get('affirmed', 0)} "
                     f"detached={detached} events={summary.get('delivered_events', 0)}"),
            dataset=dataset, detached=detached,
            delivered_events=summary.get('delivered_events', 0))

    def _handle_node_measure_ingest(self, m):
        """Fold finished jobs' measures into the node measurement store off
        the receiver thread — hourly by schedule, also directly invokable."""
        self.run_in_background(
            self._do_node_measure_ingest, m,
            dedup_key="node_measure_ingest", label="node_measure_ingest")

    def _do_node_measure_ingest(self, m):
        """Every finished job since the cursor, its per-stage measures folded
        into the distributions of its node environment and workload
        (site-canary docs/MEASUREMENTS.md)."""
        cmd = [sys.executable, str(NODE_MEASURE_SCRIPT)]
        if m.get('hours'):
            cmd += ['--hours', str(m['hours'])]
        if m.get('limit'):
            cmd += ['--limit', str(m['limit'])]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        self.logger.info("PRODOPS node_measure_ingest: folding finished jobs")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=NODE_MEASURE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS node_measure_ingest TIMEOUT after {NODE_MEASURE_TIMEOUT}s")
            self._log_action('node_measure_ingest', t0, outcome='timeout',
                             reason=f'timed out after {NODE_MEASURE_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  node-measure: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        if p.returncode != 0:
            reason = summary.get('error') or self._derive_reason(p)
            self.logger.error(f"PRODOPS node_measure_ingest FAILED rc={p.returncode}")
            self._log_action('node_measure_ingest', t0, outcome='error', reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info(f"PRODOPS node_measure_ingest done: {summary_line}")
        self._log_action(
            'node_measure_ingest', t0, outcome='ok',
            username=str(m.get('created_by') or ''),
            sublevel='low', live_default=False,
            summary=(f"jobs={summary.get('jobs', 0)} folded={summary.get('folded', 0)} "
                     f"rows={summary.get('rows', 0)} no_report={summary.get('no_report', 0)} "
                     f"no_task={summary.get('no_task', 0)} cursor={summary.get('cursor', '')}"),
            jobs=summary.get('jobs', 0), folded=summary.get('folded', 0))

    def _handle_outputs_ingest(self, m):
        """Write the production record of what tasks produced, off the
        receiver thread — hourly before the registrar, also invokable."""
        self.run_in_background(
            self._do_outputs_ingest, m,
            dedup_key="outputs_ingest", label="outputs_ingest")

    def _do_outputs_ingest(self, m):
        """One pass over recent PCS tasks' jobs: what each delivered goes to
        the production record, and what it owes becomes the registrar's
        worklist. Rucio holds the bytes, the record holds the truth
        (swf-epicprod docs/RUCIO_RESILIENCE.md, Measure 3)."""
        hours = str(m.get('hours') or OUTPUTS_INGEST_HOURS)
        cmd = [sys.executable, str(OUTPUTS_INGEST_SCRIPT), '--hours', hours]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        self.logger.info(f"PRODOPS outputs_ingest: last {hours} hours")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=OUTPUTS_INGEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS outputs_ingest TIMEOUT after {OUTPUTS_INGEST_TIMEOUT}s")
            self._log_action('outputs_ingest', t0, outcome='timeout',
                             reason=f'timed out after {OUTPUTS_INGEST_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  outputs-ingest: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        refused = summary.get('refused') or []
        # Exit 2 is "nothing to write", which is an ordinary quiet pass.
        if p.returncode not in (0, 2):
            self.logger.error(f"PRODOPS outputs_ingest FAILED rc={p.returncode}")
            self._log_action('outputs_ingest', t0, outcome='error',
                             reason=summary.get('error') or self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info(f"PRODOPS outputs_ingest done: {summary_line}")
        self._log_action(
            'outputs_ingest', t0,
            outcome='ok' if not refused else 'partial',
            reason='; '.join(str(r) for r in refused[:5]),
            username=str(m.get('created_by') or ''),
            sublevel='low', live_default=bool(summary.get('written')),
            summary=(f"tasks={summary.get('tasks', 0)} "
                     f"rows={summary.get('rows', 0)} "
                     f"written={summary.get('written', 0)} "
                     f"pending={summary.get('pending', 0)} "
                     f"lost={summary.get('lost', 0)}"))

    def _handle_registrar(self, m):
        """Complete pending registrations off the receiver thread — hourly by
        schedule, also directly invokable."""
        self.run_in_background(
            self._do_registrar, m,
            dedup_key="registrar", label="registrar")

    def _do_registrar(self, m):
        """Finish the bookkeeping of jobs whose output was uploaded but whose
        catalog entry could not be made. Retry lives here and nowhere else, so
        a struggling catalog meets one process rather than the fleet
        (swf-epicprod docs/RUCIO_RESILIENCE.md, Measure 2)."""
        hours = str(m.get('hours') or REGISTRAR_HOURS)
        cmd = [sys.executable, str(REGISTRAR_SCRIPT), '--hours', hours]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        self.logger.info(f"PRODOPS registrar: pending registrations, last {hours} hours")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=REGISTRAR_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS registrar TIMEOUT after {REGISTRAR_TIMEOUT}s")
            self._log_action('registrar', t0, outcome='timeout',
                             reason=f'timed out after {REGISTRAR_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  registrar: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        try:
            summary = json.loads(summary_line)
        except (ValueError, TypeError):
            summary = {}
        registered = len(summary.get('registered') or [])
        deferred = len(summary.get('deferred') or [])
        undelivered = len(summary.get('undelivered') or [])
        refused = len(summary.get('refused') or [])
        if p.returncode != 0:
            reason = summary.get('error') or self._derive_reason(p)
            self.logger.error(f"PRODOPS registrar FAILED rc={p.returncode}")
            self._log_action('registrar', t0, outcome='error', reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info(
            f"PRODOPS registrar done: {registered} registered, "
            f"{deferred} deferred, {undelivered} undelivered, {refused} refused")
        failed_rows = ((summary.get('undelivered') or []) + (summary.get('refused') or []))
        self._log_action(
            'registrar', t0,
            outcome='ok' if not (undelivered or refused) else 'partial',
            reason=('; '.join(f"{u.get('did')}: {u.get('reason')}" for u in failed_rows[:5])
                    if failed_rows else ''),
            username=str(m.get('created_by') or ''),
            sublevel='low', live_default=bool(registered or undelivered or refused),
            summary=(f"jobs={summary.get('jobs', 0)} registered={registered} "
                     f"deferred={deferred} undelivered={undelivered} refused={refused}"),
            registered=registered, deferred=deferred, undelivered=undelivered,
            refused=refused)

    def _handle_report_sweep(self, m):
        """Run the payload report sweep off the receiver thread — hourly by
        schedule, also directly invokable."""
        self.run_in_background(
            self._do_report_sweep, m,
            dedup_key="report_sweep", label="report_sweep")

    def _do_report_sweep(self, m):
        """Sweep failed jobs' payload reports: a bounded sample per failure
        signature read and filed beside the job record, the rest of that
        signature deleted unread, and a pass record posted to the gateway
        whatever the outcome. The store belongs to the gateway, so the sweep
        deletes only what it reports (swf-epicprod docs/JOB_REPORTING.md)."""
        hours = str(m.get('hours') or REPORT_SWEEP_HOURS)
        cmd = [sys.executable, str(REPORT_SWEEP_SCRIPT), '--hours', hours]
        if m.get('dry_run'):
            cmd.append('--dry-run')
        self.logger.info(f"PRODOPS report_sweep: sweeping the last {hours} hours")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=REPORT_SWEEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS report_sweep TIMEOUT after {REPORT_SWEEP_TIMEOUT}s")
            self._log_action('report_sweep', t0, outcome='timeout',
                             reason=f'timed out after {REPORT_SWEEP_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  report-sweep: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  report-sweep: {line}")
        summary = next((ln for ln in (p.stdout or '').splitlines()
                        if ln.startswith('outcome=')), '')
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS report_sweep FAILED rc={p.returncode}")
            self._log_action('report_sweep', t0, outcome='error', reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS report_sweep done")
            self._log_action('report_sweep', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=summary or 'sweep complete')

    def _handle_batch_log_learn(self, m):
        """Run the learning pass off the receiver thread — normally a
        catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_batch_log_learn, m,
            dedup_key="batch_log_learn", label="batch_log_learn")

    def _do_batch_log_learn(self, m):
        """Mine the captured condor logs into the knowledge base and rescue
        one raw log per pattern, plus every log matching no pattern, before
        retention deletes a date directory (docs/ERROR_ATTRIBUTION.md,
        Retention and learning)."""
        cmd = [sys.executable, str(BATCH_LOG_LEARN_SCRIPT), '--quiet']
        self.logger.info("PRODOPS batch_log_learn: mining the batch-record corpus")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=BATCH_LOG_LEARN_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS batch_log_learn TIMEOUT after {BATCH_LOG_LEARN_TIMEOUT}s")
            self._log_action('batch_log_learn', t0, outcome='timeout',
                             reason=f'timed out after {BATCH_LOG_LEARN_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  batch-log-learn: {line}")
        summary_line = ((p.stdout or '').strip().splitlines() or [''])[-1]
        if p.returncode != 0:
            self.logger.error(f"PRODOPS batch_log_learn FAILED rc={p.returncode}")
            self._log_action('batch_log_learn', t0, outcome='error',
                             reason=self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info(f"PRODOPS batch_log_learn done: {summary_line}")
        self._log_action('batch_log_learn', t0,
                         username=str(m.get('created_by') or ''),
                         sublevel='low', live_default=False,
                         summary=summary_line)

    def _handle_segfault_inventory(self, m):
        """Run the crash-class inventory off the receiver thread — normally a
        catalog_sync chain step, also directly invokable (days=N, since=DATE)."""
        self.run_in_background(
            self._do_segfault_inventory, m,
            dedup_key="segfault_inventory", label="segfault_inventory")

    def _do_segfault_inventory(self, m):
        """The nightly top-up of the segfault catalog (swf-epicprod
        docs/SEGFAULT_DIAGNOSIS.md): payload crashes of the last days from
        the PanDA record as EpicProdJob rows, then the record-level
        signatures of the tasks touched. The doer logs no action of its
        own under the chain; this records the one segfault_inventory
        action with the doer's counts."""
        cmd = [sys.executable, str(SEGFAULT_INVENTORY_SCRIPT), '--no-action',
               '--created-by', str(m.get('created_by') or 'catalog_sync')]
        if m.get('since'):
            cmd += ['--since', str(m['since'])]
        else:
            cmd += ['--days', str(m.get('days') or SEGFAULT_INVENTORY_DAYS)]
        self.logger.info("PRODOPS segfault_inventory: reading the crash record")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SEGFAULT_INVENTORY_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS segfault_inventory TIMEOUT after {SEGFAULT_INVENTORY_TIMEOUT}s")
            self._log_action('segfault_inventory', t0, outcome='timeout',
                             reason=f'timed out after {SEGFAULT_INVENTORY_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  segfault-inventory: {line}")
        summary = {}
        try:
            summary = json.loads(((p.stdout or '').strip().splitlines() or ['{}'])[-1])
        except Exception as e:
            self.logger.error(f"PRODOPS segfault_inventory: unreadable summary: {e}")
        if p.returncode != 0 or summary.get('error'):
            self.logger.error(f"PRODOPS segfault_inventory FAILED rc={p.returncode}")
            self._log_action('segfault_inventory', t0, outcome='error',
                             reason=str(summary.get('error') or self._derive_reason(p))[:300],
                             username=str(m.get('created_by') or ''),
                             sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        counts = {k: summary.get(k) for k in
                  ('jobs_seen', 'rows_added', 'rows_updated', 'seq_unresolved',
                   'rows_unresolved', 'tasks', 'signatures', 'signatures_new',
                   'rows_lost_checked')}
        self.logger.info(f"PRODOPS segfault_inventory done: {summary}")
        self._log_action('segfault_inventory', t0,
                         username=str(m.get('created_by') or ''),
                         sublevel='normal', live_default=True,
                         summary=(f"since {str(summary.get('since', ''))[:10]}: "
                                  f"{counts['jobs_seen']} crashed jobs, "
                                  f"{counts['rows_added']} rows added, "
                                  f"{counts['signatures']} signatures "
                                  f"({counts['signatures_new']} new)"),
                         **{k: v for k, v in counts.items() if v is not None})

    def _handle_segfault_dig(self, m):
        """The Dig action of a crash signature's page: fetch one crashed
        job's payload log and record its trace (key, optional pandaid)."""
        key = str(m.get('key') or '')
        if not key:
            self.logger.error("PRODOPS segfault_dig: missing key")
            return
        self.run_in_background(
            self._do_segfault_dig, m,
            dedup_key=f"segfault_dig:{key}", label=f"segfault_dig {key}")

    def _run_segfault_dig(self, args, label, m):
        """Run the dig script; returns (summary dict or None, reason)."""
        cmd = [sys.executable, str(SEGFAULT_DIG_SCRIPT)] + args
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SEGFAULT_DIG_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None, f'timed out after {SEGFAULT_DIG_TIMEOUT}s'
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  segfault-dig: {line[:300]}")
        summary = {}
        try:
            summary = json.loads(((p.stdout or '').strip().splitlines() or ['{}'])[-1])
        except Exception as e:
            return None, f'unreadable summary: {e}'
        if p.returncode != 0 or summary.get('error'):
            return None, str(summary.get('error') or self._derive_reason(p))[:300]
        return summary, ''

    def _do_segfault_dig(self, m):
        """One signature's dig on operator request; the result is pushed to
        the page as segfault_dig_done (docs/SSE_PUSH.md)."""
        key = str(m.get('key') or '')
        args = ['--key', key]
        if m.get('pandaid'):
            args += ['--pandaid', str(m['pandaid'])]
        self.logger.info(f"PRODOPS segfault_dig: {key}")
        t0 = time.monotonic()
        summary, reason = self._run_segfault_dig(args, key, m)
        username = str(m.get('requested_by') or '')
        if summary is None:
            self.logger.error(f"PRODOPS segfault_dig {key} FAILED: {reason}")
            self._log_action('segfault_dig', t0, outcome='error', reason=reason,
                             subject_type='crash_signature', subject_key=key,
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            self.send_message('/topic/epictopic', {
                'msg_type': 'segfault_dig_done', 'key': key, 'ok': False,
                'trace_status': 'log_unavailable', 'reason': reason})
            return
        self._log_action('segfault_dig', t0,
                         subject_type='crash_signature', subject_key=key,
                         username=username, sublevel='normal', live_default=True,
                         summary=(f"{summary.get('trace_status')}: "
                                  f"{summary.get('frame') or summary.get('reason') or ''}")[:300],
                         pandaid=summary.get('pandaid'))
        self.send_message('/topic/epictopic', {
            'msg_type': 'segfault_dig_done', 'key': key, 'ok': True,
            'pandaid': str(summary.get('pandaid') or ''),
            'trace_status': summary.get('trace_status'),
            'frame': summary.get('frame') or '',
            'reason': summary.get('reason') or '',
            'merged_into': summary.get('merged_into') or ''})

    def _handle_segfault_package(self, m):
        """Build a crashed job's reproduction package for a software expert
        (SEGFAULT_DIAGNOSIS.md, The reproduction package)."""
        if not m.get('pandaid'):
            self.logger.error("PRODOPS segfault_package: missing pandaid")
            return
        self.run_in_background(
            self._do_segfault_package, m,
            dedup_key=f"segfault_package:{m.get('pandaid')}",
            label=f"segfault_package {m.get('pandaid')}")

    def _do_segfault_package(self, m):
        pandaid = str(int(m['pandaid']))
        key = str(m.get('key') or '')
        cmd = [sys.executable, str(SEGFAULT_PACKAGE_SCRIPT), pandaid]
        t0 = time.monotonic()
        username = str(m.get('requested_by') or '')
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            self._log_action('segfault_package', t0, outcome='error',
                             reason='timed out after 600s', subject_type='crash_signature',
                             subject_key=key, username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            self.send_message('/topic/epictopic', {
                'msg_type': 'segfault_package_done', 'key': key, 'pandaid': pandaid,
                'ok': False, 'reason': 'timed out'})
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  segfault-repro-package: {line[:300]}")
        summary = {}
        try:
            summary = json.loads(((p.stdout or '').strip().splitlines() or ['{}'])[-1])
        except Exception as e:
            summary = {'error': f'unreadable summary: {e}'}
        if p.returncode != 0 or summary.get('error'):
            reason = str(summary.get('error') or self._derive_reason(p))[:300]
            self._log_action('segfault_package', t0, outcome='error', reason=reason,
                             subject_type='crash_signature', subject_key=key,
                             username=username, sublevel='normal', live_default=True,
                             level=logging.ERROR)
            self.send_message('/topic/epictopic', {
                'msg_type': 'segfault_package_done', 'key': key, 'pandaid': pandaid,
                'ok': False, 'reason': reason})
            return
        self._log_action('segfault_package', t0, subject_type='crash_signature',
                         subject_key=key, username=username, sublevel='normal',
                         live_default=True,
                         summary=f"job {pandaid}: {summary.get('tarball')} ({summary.get('bytes')} bytes)",
                         pandaid=int(pandaid), bytes=summary.get('bytes'))
        self.send_message('/topic/epictopic', {
            'msg_type': 'segfault_package_done', 'key': key, 'pandaid': pandaid,
            'ok': True, 'tarball': summary.get('tarball')})

    def _handle_segfault_diagnose(self, m):
        """Submit a crash signature's LLM study (SEGFAULT_DIAGNOSIS.md,
        Diagnosis): the Diagnose action, and the automatic trigger once a
        signature reaches reproduced with a trace."""
        key = str(m.get('key') or '')
        if not key:
            self.logger.error("PRODOPS segfault_diagnose: missing key")
            return
        self.run_in_background(
            self._do_segfault_diagnose, m,
            dedup_key=f"segfault_diagnose:{key}", label=f"segfault_diagnose {key}")

    def _do_segfault_diagnose(self, m):
        key = str(m.get('key') or '')
        cmd = [sys.executable, str(SEGFAULT_DIAGNOSIS_TRIGGER_SCRIPT), '--key', key,
               '--requested-by', str(m.get('requested_by') or m.get('created_by') or '')]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS segfault_diagnose {key} TIMEOUT")
            self.send_message('/topic/epictopic', {
                'msg_type': 'segfault_diagnose_queued', 'key': key, 'ok': False,
                'reason': 'trigger timed out'})
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  segfault-diagnosis-trigger: {line[:300]}")
        summary = {}
        try:
            summary = json.loads(((p.stdout or '').strip().splitlines() or ['{}'])[-1])
        except Exception as e:
            summary = {'error': f'unreadable summary: {e}'}
        # The trigger records its own segfault_diagnosis_triggered action;
        # the page hears whether the run is in flight.
        ok = p.returncode == 0 and not summary.get('error')
        self.logger.info(f"PRODOPS segfault_diagnose {key}: {'submitted' if ok else 'FAILED'} "
                         f"{summary} in {time.monotonic() - t0:.1f}s")
        self.send_message('/topic/epictopic', {
            'msg_type': 'segfault_diagnose_queued', 'key': key, 'ok': ok,
            'job_id': str(summary.get('job_id') or ''),
            'reason': str(summary.get('error') or '')[:300]})

    def _handle_segfault_diagnosis_completed(self, m):
        """The corun completion callback for a segfault_diagnosis run:
        enforce the artifact and register the diagnosis."""
        job_id = str(m.get('job_id') or '')
        if not job_id:
            self.logger.warning("PRODOPS segfault_diagnosis_completed: no job_id, dropping")
            return
        self.run_in_background(
            self._do_segfault_diagnosis_enforce, m,
            dedup_key=f"segfault_diagnosis_enforce:{job_id}",
            label="segfault_diagnosis_enforce")

    def _do_segfault_diagnosis_enforce(self, m):
        cmd = [sys.executable, str(SEGFAULT_DIAGNOSIS_ENFORCE_SCRIPT),
               '--job-id', str(m.get('job_id') or ''),
               '--prompt-group-id', str(m.get('prompt_group_id') or ''),
               '--page-group-id', str(m.get('page_group_id') or ''),
               '--status', str(m.get('status') or '')]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ASSESSMENT_ENFORCE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log_action('segfault_diagnosis', t0, outcome='timeout',
                             reason=f'enforcement timed out after {ASSESSMENT_ENFORCE_TIMEOUT}s',
                             sublevel='normal', live_default=True, level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  segfault-diagnosis-enforce: {line[:300]}")
        summary = {}
        try:
            summary = json.loads(((p.stdout or '').strip().splitlines() or ['{}'])[-1])
        except Exception:
            pass
        key = str(summary.get('key') or '')
        # The enforcement records the segfault_diagnosis action itself; the
        # page hears the outcome.
        self.send_message('/topic/epictopic', {
            'msg_type': 'segfault_diagnosis_done', 'key': key,
            'ok': p.returncode == 0, 'outcome': str(summary.get('outcome') or ''),
            'classification': str(summary.get('classification') or ''),
            'reason': str(summary.get('error') or '')[:300]})
        self.logger.info(f"PRODOPS segfault_diagnosis enforce {key}: {summary}")

    def _handle_live_watch(self, m):
        """Submit one live watch run (swf-epicprod EPICPROD_ASSESSMENTS.md,
        The live watch): every four hours by cron enqueue, or on request."""
        self.run_in_background(self._do_live_watch, m,
                               dedup_key="live_watch", label="live_watch")

    def _do_live_watch(self, m):
        cmd = [sys.executable, str(LIVE_WATCH_TRIGGER_SCRIPT),
               '--requested-by', str(m.get('requested_by') or m.get('created_by') or '')]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            self._log_action('live_watch_triggered', t0, outcome='timeout',
                             reason='trigger timed out after 600s',
                             sublevel='normal', live_default=True, level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  live-watch-trigger: {line[:300]}")
        # The trigger records its own live_watch_triggered action.
        self.logger.info(f"PRODOPS live_watch: rc={p.returncode} "
                         f"{(p.stdout or '').strip()[-300:]} in {time.monotonic() - t0:.1f}s")

    def _handle_live_watch_completed(self, m):
        """The corun completion callback for a live_watch run: enforce the
        artifact, keep the report, register it when what it found changed."""
        job_id = str(m.get('job_id') or '')
        if not job_id:
            self.logger.warning("PRODOPS live_watch_completed: no job_id, dropping")
            return
        self.run_in_background(
            self._do_live_watch_enforce, m,
            dedup_key=f"live_watch_enforce:{job_id}", label="live_watch_enforce")

    def _do_live_watch_enforce(self, m):
        cmd = [sys.executable, str(LIVE_WATCH_ENFORCE_SCRIPT),
               '--job-id', str(m.get('job_id') or ''),
               '--prompt-group-id', str(m.get('prompt_group_id') or ''),
               '--page-group-id', str(m.get('page_group_id') or ''),
               '--status', str(m.get('status') or '')]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ASSESSMENT_ENFORCE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log_action('live_watch', t0, outcome='timeout',
                             reason=f'enforcement timed out after {ASSESSMENT_ENFORCE_TIMEOUT}s',
                             sublevel='normal', live_default=True, level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  live-watch-enforce: {line[:300]}")
        # The enforcement records the live_watch action itself.
        self.logger.info(f"PRODOPS live_watch enforce: rc={p.returncode} "
                         f"{(p.stdout or '').strip()[-300:]}")

    def _do_segfault_dig_auto(self, m):
        """The nightly automatic dig (catalog_sync chain step): the largest
        signatures never dug, at most SEGFAULT_DIG_AUTO fetches."""
        self.logger.info(f"PRODOPS segfault_dig: automatic, up to {SEGFAULT_DIG_AUTO}")
        t0 = time.monotonic()
        summary, reason = self._run_segfault_dig(['--auto', str(SEGFAULT_DIG_AUTO)], 'auto', m)
        username = str(m.get('created_by') or '')
        if summary is None:
            self.logger.error(f"PRODOPS segfault_dig auto FAILED: {reason}")
            self._log_action('segfault_dig', t0, outcome='error', reason=reason,
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        self._log_action('segfault_dig', t0, username=username,
                         sublevel='normal', live_default=True,
                         summary=(f"automatic: {summary.get('digs')} dug, "
                                  f"{summary.get('found')} traced, "
                                  f"{summary.get('log_unavailable')} logs unavailable, "
                                  f"{summary.get('absent')} without a trace"),
                         digs=summary.get('digs'), found=summary.get('found'),
                         log_unavailable=summary.get('log_unavailable'))

    def _handle_segfault_study(self, m):
        """The nightly automatic study, directly invokable."""
        self.run_in_background(
            self._do_segfault_study_auto, m,
            dedup_key="segfault_study", label="segfault_study")

    def _do_segfault_study_auto(self, m):
        """Queue the study of traced signatures no finding reads, at most
        SEGFAULT_STUDY_AUTO a night (scripts/segfault-study-auto.py); the
        frames a finding reads are marked covered. Each study goes out as
        a segfault_diagnose message, whose trigger records the run."""
        limit = int(m.get('limit') or SEGFAULT_STUDY_AUTO)
        cmd = [sys.executable, str(SEGFAULT_STUDY_SCRIPT), '--limit', str(limit)]
        self.logger.info(f"PRODOPS segfault_study: automatic, up to {limit}")
        t0 = time.monotonic()
        username = str(m.get('created_by') or '')
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            self.logger.error("PRODOPS segfault_study TIMEOUT after 600s")
            self._log_action('segfault_study', t0, outcome='timeout',
                             reason='timed out after 600s', username=username,
                             sublevel='normal', live_default=True, level=logging.ERROR)
            return
        summary = {}
        for line in (p.stdout or '').splitlines():
            if line.startswith('{'):
                try:
                    summary = json.loads(line)
                except ValueError:
                    summary = {}
        if p.returncode != 0:
            reason = (p.stderr or '').strip()[-300:] or f'rc={p.returncode}'
            self.logger.error(f"PRODOPS segfault_study FAILED: {reason}")
            self._log_action('segfault_study', t0, outcome='error', reason=reason,
                             username=username, sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        queued, covered = summary.get('queued') or [], summary.get('covered') or []
        self.logger.info(f"PRODOPS segfault_study: queued {queued}, covered {len(covered)}")
        self._log_action('segfault_study', t0, username=username, sublevel='normal',
                         live_default=True,
                         summary=(f"{len(queued)} studies queued ({', '.join(queued)}); "
                                  f"{len(covered)} traced signatures marked covered by a finding"),
                         queued=len(queued), covered=len(covered))

    def _handle_segfault_notice(self, m):
        """The nightly notice to the swf sessions, directly invokable."""
        self.run_in_background(
            self._do_segfault_notice, m,
            dedup_key="segfault_notice", label="segfault_notice")

    def _do_segfault_notice(self, m):
        """One TJAI message to the swf sessions with the catalog census and
        the signatures awaiting a decision (scripts/segfault-nightly-notice.py);
        nothing is submitted. The action carries the counts and the message id."""
        cmd = [sys.executable, str(SEGFAULT_NOTICE_SCRIPT)]
        self.logger.info("PRODOPS segfault_notice: composing")
        t0 = time.monotonic()
        username = str(m.get('created_by') or '')
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=SEGFAULT_NOTICE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS segfault_notice TIMEOUT after {SEGFAULT_NOTICE_TIMEOUT}s")
            self._log_action('segfault_notice', t0, outcome='timeout',
                             reason=f'timed out after {SEGFAULT_NOTICE_TIMEOUT}s',
                             username=username, sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        summary = {}
        for line in (p.stdout or '').splitlines():
            if line.startswith('{'):
                try:
                    summary = json.loads(line)
                except ValueError:
                    summary = {}
        counts = summary.get('counts') or {}
        if p.returncode != 0 or summary.get('error'):
            reason = str(summary.get('error') or (p.stderr or '').strip()[-300:] or f'rc={p.returncode}')
            self.logger.error(f"PRODOPS segfault_notice FAILED: {reason}")
            self._log_action('segfault_notice', t0, outcome='error', reason=reason,
                             username=username, sublevel='normal', live_default=True,
                             level=logging.ERROR, **{k: v for k, v in counts.items() if isinstance(v, int)})
            return
        self.logger.info(f"PRODOPS segfault_notice sent: {summary.get('message_id')}")
        self._log_action('segfault_notice', t0, username=username, sublevel='normal',
                         live_default=True,
                         summary=(f"{counts.get('untraced_runnable')} need a reproduction, "
                                  f"{counts.get('traced_unread')} traced unread, "
                                  f"{counts.get('covered')} of {counts.get('signatures')} read; "
                                  f"message {summary.get('message_id')} to {summary.get('resource')}"),
                         message_id=str(summary.get('message_id') or ''),
                         **{k: v for k, v in counts.items() if isinstance(v, int)})

    def _handle_batch_log_capture(self, m):
        """Run the batch-record capture off the receiver thread — normally a
        catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_batch_log_capture, m,
            dedup_key="batch_log_capture", label="batch_log_capture")

    def _do_batch_log_capture(self, m):
        """Capture the condor event log of every failed and never-started job
        in the window, verbatim, and prune date directories past retention.
        The log is the only whole account of a batch-layer failure and of a
        job that never started, and the harvester keeps it about eighteen
        days (docs/ERROR_ATTRIBUTION.md, Batch-layer records)."""
        hours = str(m.get('hours') or BATCH_LOG_CAPTURE_HOURS)
        cmd = [sys.executable, str(BATCH_LOG_CAPTURE_SCRIPT),
               '--hours', hours, '--prune']
        self.logger.info(
            f"PRODOPS batch_log_capture: capturing the last {hours} hours")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=BATCH_LOG_CAPTURE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS batch_log_capture TIMEOUT after "
                f"{BATCH_LOG_CAPTURE_TIMEOUT}s")
            self._log_action('batch_log_capture', t0, outcome='timeout',
                             reason=f'timed out after {BATCH_LOG_CAPTURE_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  batch-log-capture: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  batch-log-capture: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS batch_log_capture FAILED rc={p.returncode}")
            self._log_action('batch_log_capture', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS batch_log_capture done")
            counts = next((ln for ln in (p.stdout or '').splitlines()
                           if ln.startswith('candidates=')), '')
            self._log_action('batch_log_capture', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=counts or 'capture complete')

    def _handle_earlier_tries(self, m):
        """Take the files a rerun has replaced out of their datasets now;
        normally a catalog_sync chain step."""
        self.run_in_background(
            self._do_earlier_tries, m,
            dedup_key="earlier_tries", label="earlier_tries")

    def _do_earlier_tries(self, m):
        """Take out of the original datasets the files of earlier tries that
        a rerun has replaced and its jobs did not take out themselves
        (swf-epicprod EPICPROD_RETRIES.md, Where a rerun writes)."""
        username = str(m.get('created_by') or '')
        t0 = time.monotonic()
        try:
            p = subprocess.run([sys.executable, str(EARLIER_TRIES_SCRIPT), '--execute'],
                               capture_output=True, text=True, timeout=EARLIER_TRIES_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log_action('earlier_tries', t0, outcome='timeout',
                             reason=f'timed out after {EARLIER_TRIES_TIMEOUT}s', username=username,
                             sublevel='low', live_default=False, level=logging.ERROR)
            return
        lines = (p.stdout or '').splitlines()
        for line in lines + (p.stderr or '').splitlines():
            self.logger.info(f"  earlier-tries: {line}")
        summary = next((line[len('SUMMARY '):] for line in reversed(lines) if line.startswith('SUMMARY ')), '')
        failed = p.returncode != 0
        self._log_action('earlier_tries', t0, outcome='error' if failed else 'ok',
                         reason=self._derive_reason(p) if failed else '', username=username,
                         sublevel='low', live_default=False,
                         level=logging.ERROR if failed else logging.INFO, summary=summary)

    def _handle_delivery_daily_rebuild(self, m):
        """Run the daily delivery-record rebuild off the receiver thread —
        normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_delivery_daily_rebuild, m,
            dedup_key="delivery_daily_rebuild", label="delivery_daily_rebuild")

    def _handle_storage_door_cycle(self, m):
        """Run one storage door cycle off the receiver thread: the doors
        production writes through, used and read (site-canary
        docs/STORAGE_DOORS.md). Enqueued every fifteen minutes; the
        cycle itself probes a door only when its interval has passed."""
        self.run_in_background(
            self._do_storage_door_cycle, m,
            dedup_key="storage_door_cycle", label="storage_door_cycle")

    def _do_storage_door_cycle(self, m):
        """One cycle of the storage door canary. The canary reports and
        production operations act: nothing here excludes anything."""
        from monitor_app.panda.storage_doors import failure_context

        cmd = [sys.executable, str(STORAGE_DOOR_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=STORAGE_DOOR_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            reason = f'timed out after {STORAGE_DOOR_TIMEOUT}s'
            context = failure_context(exc.stdout, reason)
            self.logger.error(
                f"PRODOPS storage_door_cycle TIMEOUT after {STORAGE_DOOR_TIMEOUT}s")
            self._log_action('storage_door_cycle', t0, outcome='timeout',
                             reason=reason, message=context['summary'], **context,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  storage-door-cycle: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  storage-door-cycle: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            if p.returncode == -signal.SIGTERM and self._stopping:
                reason = 'SIGTERM while the ops agent was shutting down'
            context = failure_context(p.stdout, reason)
            self.logger.error(f"PRODOPS storage_door_cycle FAILED rc={p.returncode}")
            self._log_action('storage_door_cycle', t0, outcome='error',
                             reason=reason, message=context['summary'], **context,
                             username=str(m.get('created_by') or ''),
                             sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        # The cycle records its own summary and its own notices; this is
        # the agent's line that it ran.
        self._log_action('storage_door_cycle', t0, outcome='ok',
                         username=str(m.get('created_by') or ''),
                         sublevel='low', live_default=False,
                         summary=(p.stdout or '').strip().splitlines()[-1][:200]
                         if (p.stdout or '').strip() else 'cycle complete')

    def _handle_request_sizes_build(self, m):
        """Build the request-size record off the receiver thread —
        normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_request_sizes_build, m,
            dedup_key="request_sizes_build", label="request_sizes_build")

    def _do_request_sizes_build(self, m):
        """Build the record the Request size plot page renders: every
        production request that states a number of events, read and
        summarized (swf-epicprod docs/REQUEST_SIZES.md). Cheap and
        idempotent: it reads the request records and writes one cached
        product."""
        cmd = [sys.executable, str(REQUEST_SIZES_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info("PRODOPS request_sizes_build: reading the requests")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=REQUEST_SIZES_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS request_sizes_build TIMEOUT after {REQUEST_SIZES_TIMEOUT}s")
            self._log_action('request_sizes_build', t0, outcome='timeout',
                             reason=f'timed out after {REQUEST_SIZES_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  request-sizes-build: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  request-sizes-build: {line}")
        if p.returncode != 0:
            self.logger.error(f"PRODOPS request_sizes_build FAILED rc={p.returncode}")
            self._log_action('request_sizes_build', t0, outcome='error',
                             reason=self._derive_reason(p),
                             username=str(m.get('created_by') or ''),
                             sublevel='normal', live_default=True,
                             level=logging.ERROR)
            return
        self._log_action('request_sizes_build', t0, outcome='ok',
                         username=str(m.get('created_by') or ''),
                         sublevel='low', live_default=False,
                         summary=(p.stdout or '').strip().splitlines()[0]
                         if (p.stdout or '').strip() else 'built')

    def _handle_storage_sweep(self, m):
        """Run the storage pass (swf-epicprod STORAGE.md), four-hourly by
        cron enqueue; directly invokable."""
        self.run_in_background(
            self._do_storage_sweep, m,
            dedup_key="storage_sweep", label="storage_sweep")

    def _do_storage_sweep(self, m):
        """One storage pass through the storage-sweep doer, which crawls
        the JLab catalog into the storage store and publishes the storage
        component. The doer exits 4 for a skipped pass, when another pass
        holds the store, and 3 for a pass that completed and published
        with read errors."""
        mode = 'incremental'
        username = str(m.get('created_by') or '')
        cmd = [sys.executable, str(STORAGE_SWEEP_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info(f"PRODOPS storage_sweep: {mode} pass")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=STORAGE_SWEEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS storage_sweep TIMEOUT after {STORAGE_SWEEP_TIMEOUT}s")
            self._log_action('storage_sweep', t0, outcome='timeout',
                             reason=f'timed out after {STORAGE_SWEEP_TIMEOUT}s',
                             username=username, mode=mode,
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  storage-sweep: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  storage-sweep: {line}")
        summary = {}
        for line in (p.stdout or "").splitlines():
            if line.startswith('SUMMARY '):
                try:
                    summary = json.loads(line[len('SUMMARY '):])
                except ValueError as e:
                    self.logger.error(
                        f"PRODOPS storage_sweep: bad SUMMARY line: {e}")
        if p.returncode == 4:
            reason = str(summary.get('skipped') or 'another pass holds the store')
            self.logger.info(f"PRODOPS storage_sweep skipped: {reason}")
            self._log_action('storage_sweep', t0, outcome='skipped',
                             reason=reason, username=username, mode=mode,
                             sublevel='low', live_default=False)
            return
        if p.returncode not in (0, 3):
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS storage_sweep FAILED rc={p.returncode}")
            self._log_action('storage_sweep', t0, outcome='error',
                             reason=reason, username=username, mode=mode,
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        counts = {k: summary.get(k) for k in (
            'pass_id', 'files_checked', 'datasets_checked', 'duration_s',
            'errors', 'published', 'revision', 'content_changed')
            if k in summary}
        published = (f"published revision {summary.get('revision')}"
                     if summary.get('published') else 'not published')
        text = (f"{mode} pass {summary.get('pass_id')}: "
                f"{int(summary.get('files_checked') or 0):,} files, "
                f"{int(summary.get('datasets_checked') or 0):,} locations; "
                f"{published}")
        read_errors = int(summary.get('errors') or 0)
        if read_errors:
            self.logger.warning(
                f"PRODOPS storage_sweep done with {read_errors} read errors")
            self._log_action('storage_sweep', t0, outcome='warning',
                             reason=f'{read_errors} catalog reads failed',
                             summary=text, username=username, mode=mode,
                             sublevel='low', live_default=False,
                             level=logging.WARNING, **counts)
        else:
            self.logger.info("PRODOPS storage_sweep done")
            self._log_action('storage_sweep', t0, outcome='ok', summary=text,
                             username=username, mode=mode,
                             sublevel='low', live_default=False, **counts)

    def _handle_front_cycle(self, m):
        """One decision cycle of the pressure front (swf-epicprod
        docs/CONTINUOUS_PRODUCTION.md, The dispatcher): five-minutely by
        cron enqueue, directly invokable. Deduped so a slow cycle is
        never doubled."""
        self.run_in_background(
            self._do_front_cycle, m,
            dedup_key="front_cycle", label="front_cycle")

    def _do_front_cycle(self, m):
        """Run the front-cycle doer; the per-queue decision records are
        written by the doer itself (front_decision), so this records only
        the cycle's outcome when it did not run to completion."""
        username = str(m.get('created_by') or 'front')
        cmd = [sys.executable, str(FRONT_CYCLE_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=FRONT_CYCLE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS front_cycle TIMEOUT after {FRONT_CYCLE_TIMEOUT}s")
            self._log_action('front_cycle', t0, outcome='timeout',
                             reason=f'timed out after {FRONT_CYCLE_TIMEOUT}s',
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  front-cycle: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  front-cycle: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS front_cycle FAILED rc={p.returncode}")
            self._log_action('front_cycle', t0, outcome='error', reason=reason,
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        self.logger.info("PRODOPS front_cycle done")

    def _handle_nersc_allocation_read(self, m):
        """Read the NERSC allocation balance (swf-epicprod
        docs/CONTINUOUS_PRODUCTION.md, Closed queues): hourly by cron
        enqueue, directly invokable. The doer records the read itself
        (nersc_allocation_read); deduped so reads never overlap."""
        self.run_in_background(
            self._do_nersc_allocation_read, m,
            dedup_key="nersc_allocation_read", label="nersc_allocation_read")

    def _do_nersc_allocation_read(self, m):
        username = str(m.get('created_by') or 'nersc_allocation')
        cmd = [sys.executable, str(NERSC_ALLOCATION_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=NERSC_ALLOCATION_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS nersc_allocation_read TIMEOUT after {NERSC_ALLOCATION_TIMEOUT}s")
            self._log_action('nersc_allocation_read', t0, outcome='timeout',
                             reason=f'timed out after {NERSC_ALLOCATION_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  nersc-allocation: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  nersc-allocation: {line}")
        if p.returncode != 0:
            self.logger.error(f"PRODOPS nersc_allocation_read FAILED rc={p.returncode}")
            # A doer that reached its summary recorded the unreadable
            # balance with its reason; one that died before it did not.
            if 'SUMMARY ' not in (p.stdout or ''):
                self._log_action('nersc_allocation_read', t0, outcome='error',
                                 reason=self._derive_reason(p), username=username,
                                 sublevel='normal', live_default=False,
                                 level=logging.ERROR)
            return
        self.logger.info("PRODOPS nersc_allocation_read done")

    def _handle_jev_config_neighbors(self, m):
        """Configurations like this one (swf-epicprod docs/JEV.md): all
        configurations nightly by cron enqueue, or those named in
        ``labels``. The doer records the run (jev_config_neighbors);
        deduped per selection so a nightly pass is never doubled."""
        labels = [str(x) for x in (m.get('labels') or []) if str(x).strip()]
        self.run_in_background(
            self._do_jev_config_neighbors, m,
            dedup_key="jev_config_neighbors:" + (",".join(sorted(labels)) or "all"),
            label="jev_config_neighbors")

    def _do_jev_config_neighbors(self, m):
        username = str(m.get('created_by') or 'jev_config_neighbors')
        cmd = [sys.executable, str(JEV_NEIGHBORS_SCRIPT), "--created-by", username]
        for label in (m.get('labels') or []):
            if str(label).strip():
                cmd += ["--label", str(label).strip()]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=JEV_NEIGHBORS_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS jev_config_neighbors TIMEOUT after {JEV_NEIGHBORS_TIMEOUT}s")
            self._log_action('jev_config_neighbors', t0, outcome='timeout',
                             reason=f'timed out after {JEV_NEIGHBORS_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines()[-20:]:
            self.logger.info(f"  jev-config-neighbors: {line}")
        for line in (p.stderr or "").splitlines()[-20:]:
            self.logger.info(f"  jev-config-neighbors: {line}")
        if p.returncode != 0 and 'SUMMARY ' not in (p.stdout or ''):
            self.logger.error(f"PRODOPS jev_config_neighbors FAILED rc={p.returncode}")
            self._log_action('jev_config_neighbors', t0, outcome='error',
                             reason=self._derive_reason(p), username=username,
                             sublevel='normal', live_default=False,
                             level=logging.ERROR)
            return
        self.logger.info("PRODOPS jev_config_neighbors done")

    def _handle_jev_like(self, m):
        """Configurations for a request in plain words, ranked by Jev
        (swf-epicprod docs/JEV.md), asked from the find page. Deduped per
        query key so a double click asks once."""
        key = str(m.get('key') or '')
        if not (m.get('text') and re.fullmatch(r'[0-9a-f]{16}', key)):
            self.logger.error(f"PRODOPS jev_like: missing text or bad key {key!r}")
            return
        self.run_in_background(self._do_jev_like, m,
                               dedup_key=f"jev_like:{key}", label="jev_like")

    def _do_jev_like(self, m):
        username = str(m.get('created_by') or 'jev_like')
        cmd = [sys.executable, str(JEV_LIKE_SCRIPT), "--text", str(m['text']),
               "--created-by", username]
        if m.get('response_url'):
            cmd += ["--response-url", str(m['response_url'])]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=JEV_LIKE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log_action('jev_like', t0, outcome='timeout',
                             reason=f'timed out after {JEV_LIKE_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=False, level=logging.ERROR)
            p = None
        if p is not None:
            for line in (p.stdout or "").splitlines()[-5:]:
                self.logger.info(f"  jev-like: {line}")
            if p.returncode != 0 and 'SUMMARY ' not in (p.stdout or ''):
                self._log_action('jev_like', t0, outcome='error',
                                 reason=self._derive_reason(p), username=username,
                                 sublevel='normal', live_default=False,
                                 level=logging.ERROR)
        # The page waits on this event whatever the outcome; the stored
        # answer carries the error when there is one.
        self.send_message('/topic/epictopic', {'msg_type': 'jev_like_ready',
                                               'key': str(m['key'])})

    def _handle_gke_pilot_cycle(self, m):
        """One cycle of the BNL_ePIC_GOOGLE_es pilot flow (swf-epicprod
        docs/GKE_PILOT_FLOW.md): pilot pods started in the GKE cluster in
        step with the queue's activated jobs. By cron enqueue, directly
        invokable; deduped so a slow cycle is never doubled."""
        self.run_in_background(
            self._do_gke_pilot_cycle, m,
            dedup_key="gke_pilot_cycle", label="gke_pilot_cycle")

    def _do_gke_pilot_cycle(self, m):
        """Run the gke-pilot-cycle doer; the doer records its own cycle
        (gke_pilot_cycle), so this records only a cycle that did not run to
        completion."""
        username = str(m.get('created_by') or 'gke_pilots')
        cmd = [sys.executable, str(GKE_PILOT_CYCLE_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=GKE_PILOT_CYCLE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS gke_pilot_cycle TIMEOUT after {GKE_PILOT_CYCLE_TIMEOUT}s")
            self._log_action('gke_pilot_cycle', t0, outcome='timeout',
                             reason=f'timed out after {GKE_PILOT_CYCLE_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  gke-pilot-cycle: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  gke-pilot-cycle: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS gke_pilot_cycle FAILED rc={p.returncode}")
            self._log_action('gke_pilot_cycle', t0, outcome='error', reason=reason,
                             username=username, sublevel='normal',
                             live_default=False, level=logging.ERROR)
            return
        self.logger.info("PRODOPS gke_pilot_cycle done")

    def _handle_harvester_stdout_capture(self, m):
        """Copy the harvester's stdout of the jobs worth keeping while the
        PanDA cache holds it (docs/EPICPROD_OPS.md, Harvester stdout
        records): hourly by cron enqueue, directly invokable."""
        self.run_in_background(
            self._do_harvester_stdout_capture, m,
            dedup_key="harvester_stdout_capture", label="harvester_stdout_capture")

    def _do_harvester_stdout_capture(self, m):
        cmd = [sys.executable, str(HARVESTER_STDOUT_SCRIPT), '--prune']
        if m.get('days'):
            cmd += ['--days', str(m['days'])]
        username = str(m.get('created_by') or '')
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=HARVESTER_STDOUT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS harvester_stdout_capture TIMEOUT after {HARVESTER_STDOUT_TIMEOUT}s")
            self._log_action('harvester_stdout_capture', t0, outcome='timeout',
                             reason=f'timed out after {HARVESTER_STDOUT_TIMEOUT}s',
                             username=username, sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  harvester-stdout-capture: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  harvester-stdout-capture: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS harvester_stdout_capture FAILED rc={p.returncode}")
            self._log_action('harvester_stdout_capture', t0, outcome='error', reason=reason,
                             username=username, sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        counts = next((ln for ln in (p.stdout or '').splitlines()
                       if ln.startswith('candidates=')), '')
        parsed = {}
        for tok in counts.split():
            k, _, v = tok.partition('=')
            if v.isdigit():
                parsed[k] = int(v)
        self.logger.info("PRODOPS harvester_stdout_capture done")
        self._log_action('harvester_stdout_capture', t0, username=username,
                         sublevel='normal' if parsed.get('captured') or parsed.get('gone') else 'low',
                         live_default=False, summary=counts or 'capture complete', **parsed)

    def _handle_worker_record_capture(self, m):
        """Copy the NERSC queues' harvester worker records into our store
        before PanDA's three-month window drops them (docs/EPICPROD_OPS.md,
        Harvester worker records): nightly by cron enqueue, directly
        invokable."""
        self.run_in_background(
            self._do_worker_record_capture, m,
            dedup_key="worker_record_capture", label="worker_record_capture")

    def _do_worker_record_capture(self, m):
        cmd = [sys.executable, str(WORKER_RECORD_SCRIPT)]
        if m.get('days'):
            cmd += ['--days', str(m['days'])]
        username = str(m.get('created_by') or '')
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=WORKER_RECORD_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS worker_record_capture TIMEOUT after {WORKER_RECORD_TIMEOUT}s")
            self._log_action('worker_record_capture', t0, outcome='timeout',
                             reason=f'timed out after {WORKER_RECORD_TIMEOUT}s',
                             username=username, sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in ((p.stdout or "") + (p.stderr or "")).splitlines():
            self.logger.info(f"  worker-record-capture: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS worker_record_capture FAILED rc={p.returncode}")
            self._log_action('worker_record_capture', t0, outcome='error', reason=reason,
                             username=username, sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        counts = next((ln for ln in (p.stdout or '').splitlines()
                       if ln.startswith('read=')), '')
        parsed = {}
        for tok in counts.split():
            k, _, v = tok.partition('=')
            if v.isdigit():
                parsed[k] = int(v)
        self.logger.info("PRODOPS worker_record_capture done")
        self._log_action('worker_record_capture', t0, username=username, sublevel='low',
                         live_default=False, summary=counts or 'capture complete', **parsed)

    def _handle_node_guard_cycle(self, m):
        """One cycle of the node guard (site-canary docs/NODE_GUARD.md):
        five-minutely by cron enqueue, directly invokable. Deduped so a
        slow cycle is never doubled."""
        self.run_in_background(
            self._do_node_guard_cycle, m,
            dedup_key="node_guard_cycle", label="node_guard_cycle")

    def _do_node_guard_cycle(self, m):
        """Run the node-guard-cycle doer; the per-node records and the
        cycle record are written by the doer itself, so this records only
        a cycle that did not run to completion."""
        username = str(m.get('created_by') or 'node-guard')
        cmd = [sys.executable, str(NODE_GUARD_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=NODE_GUARD_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS node_guard_cycle TIMEOUT after {NODE_GUARD_TIMEOUT}s")
            self._log_action('node_guard_cycle', t0, outcome='timeout',
                             reason=f'timed out after {NODE_GUARD_TIMEOUT}s',
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  node-guard-cycle: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  node-guard-cycle: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS node_guard_cycle FAILED rc={p.returncode}")
            self._log_action('node_guard_cycle', t0, outcome='error', reason=reason,
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        self.logger.info("PRODOPS node_guard_cycle done")

    def _handle_es_closeout_cycle(self, m):
        """One cycle of the preemption close-out (swf-epicprod
        swf_epicprod/es_closeout.py): five-minutely by cron enqueue,
        directly invokable. Deduped so a slow cycle is never doubled."""
        self.run_in_background(
            self._do_es_closeout_cycle, m,
            dedup_key="es_closeout_cycle", label="es_closeout_cycle")

    def _do_es_closeout_cycle(self, m):
        """Run the es-closeout-cycle doer; each close-out and the cycle
        record are written by the doer itself, so this records only a
        cycle that did not run to completion."""
        username = str(m.get('created_by') or 'es-closeout')
        cmd = [sys.executable, str(ES_CLOSEOUT_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ES_CLOSEOUT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS es_closeout_cycle TIMEOUT after {ES_CLOSEOUT_TIMEOUT}s")
            self._log_action('es_closeout_cycle', t0, outcome='timeout',
                             reason=f'timed out after {ES_CLOSEOUT_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  es-closeout-cycle: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  es-closeout-cycle: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS es_closeout_cycle FAILED rc={p.returncode}")
            self._log_action('es_closeout_cycle', t0, outcome='error', reason=reason,
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        self.logger.info("PRODOPS es_closeout_cycle done")

    def _handle_dataset_check(self, m):
        """The ended tasks' output datasets against their jobs (swf-epicprod
        pcs/dataset_check.py): hourly by cron enqueue, directly invokable.
        Deduped so a slow check is never doubled."""
        self.run_in_background(
            self._do_dataset_check, m,
            dedup_key="dataset_check", label="dataset_check")

    def _do_dataset_check(self, m):
        """Run the dataset-check doer. Its findings are the dataset_content
        alarm's to raise; the action record says what the run read."""
        username = str(m.get('created_by') or 'dataset-check')
        t0 = time.monotonic()
        try:
            p = subprocess.run([sys.executable, str(DATASET_CHECK_SCRIPT)],
                               capture_output=True, text=True, timeout=DATASET_CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(f"PRODOPS dataset_check TIMEOUT after {DATASET_CHECK_TIMEOUT}s")
            self._log_action('dataset_check', t0, outcome='timeout',
                             reason=f'timed out after {DATASET_CHECK_TIMEOUT}s',
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines() + (p.stderr or "").splitlines():
            self.logger.info(f"  dataset-check: {line}")
        if p.returncode != 0:
            self.logger.error(f"PRODOPS dataset_check FAILED rc={p.returncode}")
            self._log_action('dataset_check', t0, outcome='error', reason=self._derive_reason(p),
                             username=username, sublevel='normal',
                             live_default=True, level=logging.ERROR)
            return
        summary = next((json.loads(line[len('SUMMARY '):]) for line in reversed(p.stdout.splitlines())
                        if line.startswith('SUMMARY ')), {})
        self._log_action('dataset_check', t0, outcome='ok', username=username,
                         sublevel='low', live_default=False, **summary)
        self.logger.info("PRODOPS dataset_check done")

    def _handle_cric_declared_state(self, m):
        """The declared record from CRIC (swf-epicprod
        docs/CONTINUOUS_PRODUCTION.md, Declared downtime): ten-minutely
        by cron enqueue, directly invokable. Deduped so a slow read is
        never doubled."""
        self.run_in_background(
            self._do_cric_declared_state, m,
            dedup_key="cric_declared_state", label="cric_declared_state")

    def _do_cric_declared_state(self, m):
        """Run the declared-state doer; it writes the record and its own
        declared_state_sync action, so this records only a run that did
        not complete."""
        username = str(m.get('created_by') or 'cric_declared_state')
        cmd = [sys.executable, str(DECLARED_STATE_SCRIPT), "--created-by", username]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=DECLARED_STATE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS cric_declared_state TIMEOUT after {DECLARED_STATE_TIMEOUT}s")
            self._log_action('cric_declared_state', t0, outcome='timeout',
                             reason=f'timed out after {DECLARED_STATE_TIMEOUT}s',
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  cric-declared-state: {line[:300]}")
        summary = (p.stdout or "").strip().splitlines()[-1:] or ["{}"]
        if p.returncode != 0:
            self.logger.error(
                f"PRODOPS cric_declared_state FAILED rc={p.returncode}: {summary[0][:300]}")
            return
        self.logger.info(f"PRODOPS cric_declared_state done: {summary[0][:300]}")

    def _handle_campaign_config_propose(self, m):
        """Run the campaign configuration proposer (swf-monitor
        docs/PINGS.md, Pings with a remedy): a catalog_sync chain step,
        also directly invokable."""
        self.run_in_background(
            self._do_campaign_config_propose, m,
            dedup_key="campaign_config_propose",
            label="campaign_config_propose")

    def _do_campaign_config_propose(self, m):
        """Propose, through the AI proposal subsystem, a ping and its
        remedy for every campaign edition with tasks and no Standard
        Production configuration; withdraw proposals whose finding no
        longer holds. Nothing is created without a person's approval."""
        username = str(m.get('created_by') or '')
        cmd = [sys.executable, str(CONFIG_PROPOSER_SCRIPT), "--apply",
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info("PRODOPS campaign_config_propose: scanning editions")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CONFIG_PROPOSER_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS campaign_config_propose TIMEOUT after "
                f"{CONFIG_PROPOSER_TIMEOUT}s")
            self._log_action('campaign_config_propose', t0, outcome='timeout',
                             reason=f'timed out after {CONFIG_PROPOSER_TIMEOUT}s',
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  propose-campaign-configs: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  propose-campaign-configs: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS campaign_config_propose FAILED rc={p.returncode}")
            self._log_action('campaign_config_propose', t0, outcome='error',
                             reason=reason, username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        summary = {}
        for line in (p.stdout or "").splitlines():
            if line.startswith('SUMMARY '):
                try:
                    summary = json.loads(line[len('SUMMARY '):])
                except ValueError as e:
                    self.logger.error(
                        f"PRODOPS campaign_config_propose: bad SUMMARY: {e}")
        editions = summary.get('editions') or []
        pings = (summary.get('pings') or {}).get('proposed') or []
        text = (f"{len(editions)} edition(s) without a standard configuration"
                + (f": {', '.join(editions)}" if editions else '')
                + f"; {len(pings)} new ping(s) proposed, "
                  f"{summary.get('withdrawn', 0)} withdrawn, "
                  f"{len(summary.get('fulfilled') or [])} open ping(s) fulfilled"
                + (f", {len(summary['errors'])} fulfilment error(s)"
                   if summary.get('errors') else ''))
        self.logger.info(f"PRODOPS campaign_config_propose done: {text}")
        self._log_action('campaign_config_propose', t0, outcome='ok',
                         summary=text, username=username, sublevel='low',
                         live_default=False, findings=len(editions),
                         editions=editions,
                         withdrawn=summary.get('withdrawn', 0))

    def _handle_credential_ping_propose(self, m):
        """Run the credential expiry proposer (swf-monitor docs/PINGS.md):
        a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_credential_ping_propose, m,
            dedup_key="credential_ping_propose",
            label="credential_ping_propose")

    def _handle_certificate_ping_propose(self, m):
        """Run the host certificate proposer (swf-monitor docs/PINGS.md):
        a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_certificate_ping_propose, m,
            dedup_key="certificate_ping_propose",
            label="certificate_ping_propose")

    def _do_credential_ping_propose(self, m):
        """Propose a ping on the expiry of every production credential whose
        date can be read, and fulfilment of an open ping whose credential has
        since been renewed. Nothing is entered without a person's approval."""
        self._do_expiry_ping_propose(
            m, 'credential_ping_propose', CREDENTIAL_PROPOSER_SCRIPT,
            'propose-credential-pings')

    def _do_certificate_ping_propose(self, m):
        """The same over the certificates the PanDA and OSG service hosts
        serve, including one served without its issuing intermediate."""
        self._do_expiry_ping_propose(
            m, 'certificate_ping_propose', CERTIFICATE_PROPOSER_SCRIPT,
            'propose-certificate-pings')

    def _do_expiry_ping_propose(self, m, action, script, label):
        """The shared body of the two expiry proposers: run the doer with
        --apply and log one action record carrying what it proposed."""
        username = str(m.get('created_by') or '')
        cmd = [sys.executable, str(script), "--apply",
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info(f"PRODOPS {action}: reading expiries")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=EXPIRY_PROPOSER_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS {action} TIMEOUT after {EXPIRY_PROPOSER_TIMEOUT}s")
            self._log_action(action, t0, outcome='timeout',
                             reason=f'timed out after {EXPIRY_PROPOSER_TIMEOUT}s',
                             username=username, sublevel='low',
                             live_default=False, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  {label}: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  {label}: {line}")
        if p.returncode != 0:
            self.logger.error(f"PRODOPS {action} FAILED rc={p.returncode}")
            self._log_action(action, t0, outcome='error',
                             reason=self._derive_reason(p), username=username,
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        summary = {}
        for line in (p.stdout or "").splitlines():
            if line.startswith('SUMMARY '):
                try:
                    summary = json.loads(line[len('SUMMARY '):])
                except ValueError as e:
                    self.logger.error(f"PRODOPS {action}: bad SUMMARY: {e}")
        proposed = summary.get('proposed') or []
        fulfil = summary.get('fulfil_proposed') or []
        text = (f"{summary.get('findings', 0)} expiry(s) read; "
                f"{len(proposed)} new ping(s) proposed, "
                f"{len(fulfil)} fulfilment(s) proposed, "
                f"{summary.get('withdrawn', 0)} withdrawn"
                + (f"; {len(summary['errors'])} error(s)"
                   if summary.get('errors') else ''))
        self.logger.info(f"PRODOPS {action} done: {text}")
        self._log_action(action, t0, outcome='ok', summary=text,
                         username=username, sublevel='low',
                         live_default=False,
                         findings=summary.get('findings', 0),
                         proposed=proposed,
                         withdrawn=summary.get('withdrawn', 0))

    def _handle_rse_deletion(self, m):
        """Preview or remove datasets on a disk RSE for the monitor's
        removal page. One removal per RSE runs at a time: a confirmation
        that arrives while another request's removal runs on the same RSE
        is refused on its own request; a repeat of the running one is
        dropped."""
        phase = m.get("phase")
        deletion_id = str(m.get("deletion_id") or "")
        rse = str(m.get("rse") or "")
        if phase not in ("preview", "execute") or not deletion_id or not rse:
            self.logger.error(f"PRODOPS rse_deletion: bad message {m!r}")
            return
        if phase == "preview":
            self._record_rse_deletion_state(
                deletion_id, 'previewing', start={
                    'id': deletion_id, 'rse': rse,
                    'pattern': str(m.get("pattern") or ""),
                    'requested_by': str(m.get("created_by") or ""),
                    'confirmed_by': '',
                    'requested_at': m.get("requested_at") or _utc_now_iso()})
            self.run_in_background(
                self._do_rse_deletion, m,
                dedup_key=f"rse_deletion:preview:{deletion_id}",
                label=f"rse_deletion preview {rse}")
            return
        with self._rse_deletion_lock:
            running = self._rse_deletion_running.get(rse)
            if running == deletion_id:
                self.logger.info(f"PRODOPS rse_deletion: {deletion_id} already removing")
                return
            if running or not self.run_in_background(
                    self._do_rse_deletion, m,
                    dedup_key=f"rse_deletion:execute:{rse}",
                    label=f"rse_deletion execute {rse}"):
                self._record_rse_deletion_state(
                    deletion_id, 'failed',
                    diagnostic=f'A removal from {rse} was already in progress; '
                               'nothing was removed by this request.')
                self.send_message('/topic/epictopic', {
                    'msg_type': 'rse_deletion_done', 'deletion_id': deletion_id,
                    'phase': phase, 'rse': rse, 'status': 'failed', 'ok': False})
                return
            self._rse_deletion_running[rse] = deletion_id

    def _do_rse_deletion(self, m):
        """Run the rse-deletion doer and record its plan or outcomes on the
        request. A removal's outcomes stream from the doer one line per
        dataset and are written to the request every
        RSE_DELETION_PROGRESS_S while it runs, so a timeout or crash keeps
        what was removed. Completion is pushed on
        success and failure alike."""
        phase = m["phase"]
        rse = str(m.get("rse") or "")
        try:
            self._run_rse_deletion(m)
        finally:
            if phase == "execute":
                with self._rse_deletion_lock:
                    self._rse_deletion_running.pop(rse, None)

    def _run_rse_deletion(self, m):
        import tempfile
        phase = m["phase"]
        deletion_id = str(m["deletion_id"])
        rse = str(m.get("rse") or "")
        pattern = str(m.get("pattern") or "")
        names = list(m.get("names") or [])
        username = str(m.get("created_by") or "")
        cmd = [sys.executable, str(RSE_DELETION_SCRIPT), "--phase", phase,
               "--rse", rse, "--pattern", pattern]
        names_file = None
        if phase == "execute":
            self._record_rse_deletion_state(
                deletion_id, 'running', confirmed_by=username,
                confirmed_at=m.get("confirmed_at") or _utc_now_iso())
            names_file = tempfile.NamedTemporaryFile(
                'w', suffix='.json', prefix='rse-deletion-', delete=False)
            json.dump(names, names_file)
            names_file.close()
            cmd += ["--names-file", names_file.name]
        self.logger.info(f"PRODOPS rse_deletion: {phase} {pattern} on {rse}")
        t0 = time.monotonic()
        outcomes, final, diagnostic = [], None, ''
        timed_out = threading.Event()

        def progress():
            from swf_epicprod.rse_deletion import totals
            return {'rse': rse, 'pattern': pattern, 'datasets': list(outcomes),
                    'totals': totals(outcomes, len(names)), 'partial': True}

        # stderr to a file: a pipe read only at the end would block a
        # chatty doer once its buffer filled.
        errlog = tempfile.TemporaryFile('w+')
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=errlog, text=True)
            killer = threading.Timer(RSE_DELETION_TIMEOUT,
                                     lambda: (timed_out.set(), p.kill()))
            killer.start()
            last_write = time.monotonic()
            try:
                for line in p.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.pop('event', '')
                    if kind == 'outcome':
                        outcomes.append(event)
                        if time.monotonic() - last_write > RSE_DELETION_PROGRESS_S:
                            self._record_rse_deletion_state(
                                deletion_id, 'running', result=progress())
                            last_write = time.monotonic()
                    elif kind == 'result':
                        final = event
                    elif kind == 'error':
                        diagnostic = str(event.get('error') or 'doer error')
                p.wait()
            finally:
                killer.cancel()
            errlog.seek(0)
            for line in (errlog.read() or "").splitlines()[-20:]:
                self.logger.info(f"  rse-deletion: {line}")
            if timed_out.is_set():
                diagnostic = f'timed out after {RSE_DELETION_TIMEOUT}s'
            elif final is None and not diagnostic:
                diagnostic = f'doer rc={p.returncode} gave no result'
        except Exception as exc:                              # noqa: BLE001
            diagnostic = f'doer could not run: {exc}'
        finally:
            errlog.close()
            if names_file:
                try:
                    os.unlink(names_file.name)
                except OSError:
                    pass
        if phase == "preview":
            status = 'failed' if (diagnostic or final is None) else 'previewed'
            self._record_rse_deletion_state(
                deletion_id, status, diagnostic=diagnostic,
                plan=final if status == 'previewed' else None)
            totals = (final or {}).get('totals') or {}
            self._log_action('rse_deletion_preview', t0,
                             outcome='ok' if status == 'previewed' else 'error',
                             reason=diagnostic, subject_type='rse',
                             subject_key=rse, username=username,
                             sublevel='low', message=pattern,
                             request_id=deletion_id, pattern=pattern,
                             status=status,
                             matched=totals.get('datasets', 0),
                             eligible=totals.get('eligible', 0),
                             eligible_bytes=totals.get('eligible_bytes', 0))
        else:
            result = final if final is not None and not diagnostic else (
                progress() if outcomes else None)
            totals = (result or {}).get('totals') or {}
            if diagnostic:
                status = 'failed'
            else:
                status = 'partial' if totals.get('failed') else 'done'
            self._record_rse_deletion_state(
                deletion_id, status, diagnostic=diagnostic, result=result)
            removed = [o.get('name') for o in (result or {}).get('datasets') or []
                       if o.get('outcome') == 'removed']
            # The action record is the record that stands: who, what and
            # how much, with the removed datasets named.
            self._log_action('rse_deletion', t0,
                             outcome='ok' if status == 'done' else 'error',
                             reason=diagnostic, subject_type='rse',
                             subject_key=rse, username=username,
                             sublevel='high', live_default=True,
                             level=logging.INFO if status == 'done' else logging.ERROR,
                             message=f'{pattern}: removed {totals.get("removed", 0)} '
                                     f'datasets ({totals.get("removed_bytes", 0) / 1e12:.2f} TB) '
                                     f'from {rse}',
                             request_id=deletion_id, pattern=pattern,
                             status=status,
                             removed=totals.get('removed', 0),
                             removed_files=totals.get('removed_files', 0),
                             removed_bytes=totals.get('removed_bytes', 0),
                             skipped=totals.get('skipped', 0),
                             failed=totals.get('failed', 0),
                             datasets=removed)
        self.send_message('/topic/epictopic', {
            'msg_type': 'rse_deletion_done', 'deletion_id': deletion_id,
            'phase': phase, 'rse': rse, 'status': status,
            'ok': status in ('previewed', 'done')})

    def _record_rse_deletion_state(self, deletion_id, status, *, diagnostic='',
                                   plan=None, result=None, start=None, **fields):
        """Write a removal request's working state, the file the monitor's
        removal page reads ($SWF_TMP_DIR/rse-deletions/<id>.json; no table
        holds the requests). Replaced whole through a rename, so the page
        never reads a half-written file. Never raises."""
        try:
            directory = Path(SWF_TMP_DIR) / "rse-deletions"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{deletion_id}.json"
            with self._rse_deletion_lock:
                record = dict(start or {})
                if not start:
                    try:
                        with open(path) as f:
                            record = json.load(f)
                    except (OSError, ValueError):
                        record = {'id': deletion_id}
                now = _utc_now_iso()
                record.update(fields, status=status, updated_at=now)
                if diagnostic or status != 'running':
                    record['diagnostic'] = str(diagnostic or '')
                if plan is not None:
                    record['plan'] = plan
                if result is not None:
                    record['result'] = result
                if status == 'previewed':
                    record['previewed_at'] = now
                if status in ('done', 'partial', 'failed'):
                    record['completed_at'] = now
                tmp = path.with_suffix('.tmp')
                with open(tmp, 'w') as f:
                    json.dump(record, f)
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)
            return True
        except Exception as exc:                              # noqa: BLE001
            self.logger.error(
                f"PRODOPS rse_deletion state write failed ({deletion_id} {status}): {exc}")
            return False

    def _record_panda_operation_state(self, operation_id, status, *,
                                      diagnostic='', observed_status='',
                                      evidence=None):
        """Persist an agent lifecycle transition through the monitor API."""
        if not operation_id:
            return False
        headers = {}
        if MONITOR_API_TOKEN:
            headers['Authorization'] = f'Token {MONITOR_API_TOKEN}'
        try:
            response = requests.post(
                f"{MONITOR_HTTP_URL.rstrip('/')}/api/panda/task-operations/"
                f"{operation_id}/state/",
                json={
                    'status': status,
                    'diagnostic': diagnostic,
                    'observed_status': observed_status,
                    'evidence': evidence or {},
                },
                headers=headers,
                timeout=ACTION_LOG_TIMEOUT,
            )
            response.raise_for_status()
            return True
        except Exception as exc:
            self.logger.error(
                f"PRODOPS panda operation state post failed "
                f"({operation_id} {status}): {exc}")
            return False

    def _do_delivery_daily_rebuild(self, m):
        """Rebuild the per-ET-day, per-PC registered-basis delivery
        record from the JLab Rucio inventory — the record the Snapper
        campaign view's curves draw from. Full idempotent reconstruction
        through end of yesterday (CAMPAIGN_DELIVERY.md, Ongoing
        production)."""
        cmd = [sys.executable, str(DELIVERY_DAILY_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info("PRODOPS delivery_daily_rebuild: reconstructing")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=DELIVERY_DAILY_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS delivery_daily_rebuild TIMEOUT after {DELIVERY_DAILY_TIMEOUT}s")
            self._log_action('delivery_daily_rebuild', t0, outcome='timeout',
                             reason=f'timed out after {DELIVERY_DAILY_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  delivery-daily-rebuild: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  delivery-daily-rebuild: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS delivery_daily_rebuild FAILED rc={p.returncode}")
            self._log_action('delivery_daily_rebuild', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS delivery_daily_rebuild done")
            summary = {}
            for line in (p.stdout or "").splitlines():
                if line.startswith('SUMMARY '):
                    try:
                        summary = json.loads(line[len('SUMMARY '):])
                    except ValueError as e:
                        self.logger.error(
                            f"PRODOPS delivery_daily_rebuild: bad SUMMARY "
                            f"line: {e}")
            # The event's summary states the newest recorded day's
            # arrivals — one-day counts, files only (event coverage is
            # incomplete until measurement is reliable); the notice
            # router delivers it verbatim (NOTICE_ROUTING.md).
            from datetime import datetime as _dt
            day = str((summary or {}).get("newest_day") or "")
            if day:
                parts = []
                for name, block in sorted(
                        ((summary or {}).get("newest_arrivals") or {}).items()):
                    files = int((block or {}).get("files") or 0)
                    if files:
                        parts.append(f"{name} +{files:,} files")
                day_label = _dt.fromisoformat(day).strftime("%b %-d")
                day_line = (f"newest day {day_label}: "
                            + (" · ".join(parts) if parts else "no new files"))
            else:
                day_line = 'no newest_day in rebuild summary'
                self.logger.error(
                    "PRODOPS delivery_daily_rebuild: no newest_day in "
                    "rebuild summary")
            self._log_action('delivery_daily_rebuild', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='low', live_default=False,
                             summary=day_line,
                             url='/snapper/epicprod/campaign/')

    def _handle_epic_prod_past_import(self, m):
        """Run the past-campaign output ingest off the receiver thread —
        normally a catalog_sync chain step, also directly invokable."""
        self.run_in_background(
            self._do_epic_prod_past_import, m,
            dedup_key="epic_prod_past_import", label="epic_prod_past_import")

    def _do_epic_prod_past_import(self, m):
        """Pull the epic-prod clone and re-run the idempotent FULL/RECO
        past-campaign ingest, so recorded production content for every
        campaign tracks what the production team publishes — clockwork,
        not a button."""
        cmd = [sys.executable, str(PAST_IMPORT_SCRIPT),
               "--created-by", str(m.get('created_by') or 'prodops_agent')]
        self.logger.info("PRODOPS epic_prod_past_import: pull + ingest")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=PAST_IMPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS epic_prod_past_import TIMEOUT after {PAST_IMPORT_TIMEOUT}s")
            self._log_action('past_import', t0, outcome='timeout',
                             reason=f'timed out after {PAST_IMPORT_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  epic-prod-past-import: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  epic-prod-past-import: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS epic_prod_past_import FAILED rc={p.returncode}")
            self._log_action('past_import', t0, outcome='error', reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS epic_prod_past_import done")
            self._log_action('past_import', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             summary=((p.stdout or '').splitlines() or [''])[-1])

    def _handle_evgen_rucio_update(self, m):
        """Assimilate the JLab Rucio EVGEN inventory off the receiver thread — a
        live JLab fetch + per-dataset match, too slow for the web request.
        Deduped to one assimilation at a time."""
        self.run_in_background(
            self._do_evgen_rucio_update, m,
            dedup_key="evgen_rucio_update", label="evgen_rucio_update")

    def _do_evgen_rucio_update(self, m):
        """Run the EVGEN assimilation doer (--apply); push completion on success
        AND failure so the catalog never hangs on 'Updating…'. See docs/SSE_PUSH.md."""
        cmd = [sys.executable, str(EVGEN_RUCIO_SCRIPT), "--apply"]
        self.logger.info("PRODOPS evgen_rucio_update: assimilating JLab Rucio EVGEN")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=EVGEN_RUCIO_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS evgen_rucio_update TIMEOUT after {EVGEN_RUCIO_TIMEOUT}s")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_rucio_ready', 'ok': False,
                'error': f'timed out after {EVGEN_RUCIO_TIMEOUT}s'})
            self._log_action('evgen_sweep', t0, outcome='timeout',
                             reason=f'timed out after {EVGEN_RUCIO_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  import-evgen-rucio: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  import-evgen-rucio: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS evgen_rucio_update FAILED rc={p.returncode}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_rucio_ready', 'ok': False, 'error': reason})
            self._log_action('evgen_sweep', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR)
        else:
            self.logger.info("PRODOPS evgen_rucio_update done")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_rucio_ready', 'ok': True})
            self._log_action('evgen_sweep', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True,
                             summary='EVGEN input datasets re-resolved '
                                     'from JLab Rucio')

    def _handle_evgen_register(self, m):
        """Register one EVGEN input directory in JLab Rucio off the receiver
        thread — door listing, per-file checksums, and the Rucio writes are
        minutes of network time. Deduped per path so a double click cannot
        run two registrations of the same directory at once."""
        path = str(m.get("path") or "").strip()
        if not path.startswith("/EVGEN/"):
            self.logger.error(f"PRODOPS evgen_register: bad path {path!r}")
            return
        self.run_in_background(
            self._do_evgen_register, m,
            dedup_key=f"evgen_register:{path}", label=f"evgen_register {path}")

    def _do_evgen_register(self, m):
        """Run the registration doer for one path; push evgen_register_ready
        with the doer's summary on every outcome (the page never hangs), and
        on success run the EVGEN assimilation inline so the new dataset is in
        the recorded inventory — and matched — before evgen_rucio_ready lands.
        The doer's last stdout line is its JSON summary; stderr is its log."""
        path = str(m["path"]).strip()
        username = str(m.get("created_by") or "")
        cmd = [sys.executable, str(EVGEN_REGISTER_SCRIPT), "--path", path]
        self.logger.info(f"PRODOPS evgen_register: {path}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=EVGEN_REGISTER_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f"timed out after {EVGEN_REGISTER_TIMEOUT}s"
            self.logger.error(f"PRODOPS evgen_register TIMEOUT: {path}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_register_ready', 'ok': False,
                'path': path, 'error': reason})
            self._log_action('evgen_register', t0, outcome='timeout', reason=reason,
                             subject_type='evgen_path', subject_key=path,
                             username=username, sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  register-evgen-rucio: {line}")
        summary = {}
        try:
            summary = json.loads((p.stdout or "").strip().splitlines()[-1])
        except Exception:
            summary = {}
        counts = {k: summary[k] for k in ('files', 'bytes', 'skipped') if k in summary}
        dids = [d.get('did') for d in summary.get('datasets') or [] if d.get('did')]
        if p.returncode == 0 and summary.get('ok'):
            self.logger.info(f"PRODOPS evgen_register done: {path} -> {', '.join(dids)}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_register_ready', 'ok': True, 'path': path,
                'datasets': summary.get('datasets') or [],
                'files': summary.get('files'), 'bytes': summary.get('bytes'),
                'events_pending': True})
            self._log_action('evgen_register', t0,
                             subject_type='evgen_path', subject_key=path,
                             username=username, sublevel='high', live_default=True,
                             datasets=dids, **counts)
            # The inventory the page reads is the recorded snapshot; refresh
            # it (and the PCS match) so the registration shows at once.
            self._do_evgen_rucio_update(m)
            # Second step: event counts on the DIDs just registered, then a
            # second assimilation so the inventory carries them.
            self._count_evgen_events(m, path, username)
        else:
            reason = summary.get('error') or self._derive_reason(p)
            self.logger.error(f"PRODOPS evgen_register FAILED rc={p.returncode}: {path}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_register_ready', 'ok': False,
                'path': path, 'error': reason,
                'checksum_failed': summary.get('checksum_failed') or []})
            self._log_action('evgen_register', t0, outcome='error', reason=reason,
                             subject_type='evgen_path', subject_key=path,
                             username=username, sublevel='high', live_default=True,
                             level=logging.ERROR, datasets=dids, **counts)

    def _count_evgen_events(self, m, path, username):
        """The registration's second step: the doer's --events-only mode
        reads each file's event count through the door and records it as
        Rucio's events attribute on the file and dataset DIDs. Pushes
        evgen_events_ready on every outcome, records evgen_events, and
        re-assimilates so the inventory carries the counts (partial counts
        included; an uncounted file leaves its dataset total unset)."""
        cmd = [sys.executable, str(EVGEN_REGISTER_SCRIPT), "--path", path,
               "--events-only"]
        self.logger.info(f"PRODOPS evgen_events: {path}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=EVGEN_REGISTER_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = f"timed out after {EVGEN_REGISTER_TIMEOUT}s"
            self.logger.error(f"PRODOPS evgen_events TIMEOUT: {path}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'evgen_events_ready', 'ok': False,
                'path': path, 'error': reason})
            self._log_action('evgen_events', t0, outcome='timeout', reason=reason,
                             subject_type='evgen_path', subject_key=path,
                             username=username, sublevel='high', live_default=True,
                             level=logging.ERROR)
            return
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  register-evgen-rucio --events-only: {line}")
        summary = {}
        try:
            summary = json.loads((p.stdout or "").strip().splitlines()[-1])
        except Exception:
            summary = {}
        dids = [d.get('did') for d in summary.get('datasets') or [] if d.get('did')]
        counted = sum(d.get('counted') or 0 for d in summary.get('datasets') or [])
        ok = p.returncode == 0 and bool(summary.get('ok'))
        reason = '' if ok else (summary.get('error') or self._derive_reason(p))
        if ok:
            self.logger.info(f"PRODOPS evgen_events done: {path} events={summary.get('events')}")
        else:
            self.logger.error(f"PRODOPS evgen_events FAILED rc={p.returncode}: {path}: {reason}")
        self.send_message('/topic/epictopic', {
            'msg_type': 'evgen_events_ready', 'ok': ok, 'path': path,
            'events': summary.get('events'),
            'datasets': summary.get('datasets') or [], 'error': reason})
        self._log_action('evgen_events', t0, outcome='ok' if ok else 'error',
                         reason=reason, subject_type='evgen_path', subject_key=path,
                         username=username, sublevel='high', live_default=True,
                         level=logging.INFO if ok else logging.ERROR,
                         datasets=dids, events=summary.get('events'),
                         files_counted=counted)
        # The counts that did land belong in the inventory either way.
        self._do_evgen_rucio_update(m)

    def _handle_catalog_import(self, m):
        """Run a PCS catalog import (source epic-prod, the past-campaign
        output) off the receiver thread — the walk of ~4900 datasets is far
        too slow for the web request (which is why it moved here). Deduped
        per source."""
        source = m.get('source', '')
        self.run_in_background(
            self._do_catalog_import, m,
            dedup_key=f"catalog_import:{source}", label=f"catalog_import:{source}")

    def _do_catalog_import(self, m):
        """Run the catalog-import doer; push completion on success AND failure so
        the catalog never hangs on 'Updating…'. See docs/SSE_PUSH.md."""
        source = m.get('source', '')
        cmd = [sys.executable, str(CATALOG_IMPORT_SCRIPT), source]
        self.logger.info(f"PRODOPS catalog_import: importing {source}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CATALOG_IMPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                f"PRODOPS catalog_import {source} TIMEOUT after {CATALOG_IMPORT_TIMEOUT}s")
            self.send_message('/topic/epictopic', {
                'msg_type': 'catalog_import_ready', 'source': source, 'ok': False,
                'error': f'timed out after {CATALOG_IMPORT_TIMEOUT}s'})
            self._log_action('catalog_import', t0, outcome='timeout',
                             reason=f'timed out after {CATALOG_IMPORT_TIMEOUT}s',
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR, source=source)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  pcs-catalog-import: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  pcs-catalog-import: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(f"PRODOPS catalog_import {source} FAILED rc={p.returncode}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'catalog_import_ready', 'source': source, 'ok': False,
                'error': reason})
            self._log_action('catalog_import', t0, outcome='error',
                             reason=reason,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, level=logging.ERROR, source=source)
        else:
            summary = (p.stdout or "").strip().splitlines()
            self.logger.info(f"PRODOPS catalog_import {source} done")
            self.send_message('/topic/epictopic', {
                'msg_type': 'catalog_import_ready', 'source': source, 'ok': True,
                'summary': summary[-1] if summary else ''})
            self._log_action('catalog_import', t0,
                             username=str(m.get('created_by') or ''),
                             sublevel='high', live_default=True, source=source,
                             summary=(summary[-1] if summary else ''))

    def _handle_questionnaire_match_update(self, m):
        """Rebuild task-local questionnaire-match caches off the receiver
        thread, then push completion so the catalog button can reload."""
        self.run_in_background(
            self._do_questionnaire_match_update, m,
            dedup_key="questionnaire_match_update",
            label="questionnaire_match_update")

    def _do_questionnaire_match_update(self, m):
        created_by = m.get('created_by') or 'questionnaire_match'
        cmd = [
            sys.executable, str(QUESTIONNAIRE_MATCH_SCRIPT),
            "--updated-by", str(created_by),
        ]
        self.logger.info("PRODOPS questionnaire_match_update: rebuilding cache")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=QUESTIONNAIRE_MATCH_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                "PRODOPS questionnaire_match_update TIMEOUT after "
                f"{QUESTIONNAIRE_MATCH_TIMEOUT}s")
            self.send_message('/topic/epictopic', {
                'msg_type': 'questionnaire_match_ready', 'ok': False,
                'error': f'timed out after {QUESTIONNAIRE_MATCH_TIMEOUT}s'})
            self._log_action('questionnaire_match', t0, outcome='timeout',
                             reason=f'timed out after {QUESTIONNAIRE_MATCH_TIMEOUT}s',
                             username=str(created_by), level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  update-questionnaire-matches: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  update-questionnaire-matches: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS questionnaire_match_update FAILED rc={p.returncode}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'questionnaire_match_ready', 'ok': False,
                'error': reason})
            self._log_action('questionnaire_match', t0, outcome='error',
                             reason=reason,
                             username=str(created_by), level=logging.ERROR)
        else:
            summary = (p.stdout or "").strip()
            self.logger.info("PRODOPS questionnaire_match_update done")
            self.send_message('/topic/epictopic', {
                'msg_type': 'questionnaire_match_ready', 'ok': True,
                'summary': summary})
            self._log_action('questionnaire_match', t0, username=str(created_by))

    def _handle_campaign_progress_refresh(self, m):
        """Rebuild current campaign progress data + progress table cache."""
        now = time.time()
        if now - self._campaign_progress_last_start < CAMPAIGN_PROGRESS_MIN_INTERVAL:
            self.logger.warning("PRODOPS campaign_progress_refresh: cooldown active, dropping duplicate")
            return
        self._campaign_progress_last_start = now
        self.run_in_background(
            self._do_campaign_progress_refresh, m,
            dedup_key="campaign_progress_refresh",
            label="campaign_progress_refresh")

    def _do_campaign_progress_refresh(self, m):
        created_by = m.get('created_by') or 'progress_refresh'
        cmd = [
            sys.executable, str(CAMPAIGN_PROGRESS_SCRIPT),
            "--generated-by", str(created_by),
        ]
        self.logger.info("PRODOPS campaign_progress_refresh: rebuilding progress cache")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CAMPAIGN_PROGRESS_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.error(
                "PRODOPS campaign_progress_refresh TIMEOUT after "
                f"{CAMPAIGN_PROGRESS_TIMEOUT}s")
            self.send_message('/topic/epictopic', {
                'msg_type': 'campaign_progress_ready', 'ok': False,
                'error': f'timed out after {CAMPAIGN_PROGRESS_TIMEOUT}s'})
            self._log_action('progress_refresh', t0, outcome='timeout',
                             reason=f'timed out after {CAMPAIGN_PROGRESS_TIMEOUT}s',
                             username=str(created_by), level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  refresh-campaign-progress: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  refresh-campaign-progress: {line}")
        if p.returncode != 0:
            reason = self._derive_reason(p)
            self.logger.error(
                f"PRODOPS campaign_progress_refresh FAILED rc={p.returncode}")
            self.send_message('/topic/epictopic', {
                'msg_type': 'campaign_progress_ready', 'ok': False,
                'error': reason})
            self._log_action('progress_refresh', t0, outcome='error',
                             reason=reason,
                             username=str(created_by), level=logging.ERROR)
        else:
            summary = (p.stdout or "").strip()
            self.logger.info("PRODOPS campaign_progress_refresh done")
            self.send_message('/topic/epictopic', {
                'msg_type': 'campaign_progress_ready', 'ok': True,
                'summary': summary})
            self._log_action('progress_refresh', t0, username=str(created_by))

    def _handle_assessment_completed(self, m):
        job_id = str(m.get('job_id') or '')
        if not job_id:
            self.logger.warning("PRODOPS assessment_completed: no job_id, dropping")
            return
        self.run_in_background(
            self._do_assessment_enforce, m,
            dedup_key=f"assessment_enforce:{job_id}",
            label="assessment_enforce")

    def _do_assessment_enforce(self, m):
        cmd = [
            sys.executable, "-m", "swf_epicprod.assessment.enforce",
            "--job-id", str(m.get('job_id') or ''),
            "--prompt-group-id", str(m.get('prompt_group_id') or ''),
            "--page-group-id", str(m.get('page_group_id') or ''),
            "--status", str(m.get('status') or ''),
            "--timing", str(m.get('timing') or ''),
        ]
        self.logger.info(f"PRODOPS assessment_enforce: job {m.get('job_id')}")
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ASSESSMENT_ENFORCE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log_action('assessment_enforce', t0, outcome='timeout',
                             reason=f'timed out after {ASSESSMENT_ENFORCE_TIMEOUT}s',
                             sublevel='high', level=logging.ERROR)
            return
        for line in (p.stdout or "").splitlines():
            self.logger.info(f"  assessment-enforce: {line}")
        for line in (p.stderr or "").splitlines():
            self.logger.info(f"  assessment-enforce: {line}")
        if p.returncode != 0:
            # The doer logs its own detailed outcomes; this catches a doer
            # that died before it could.
            self._log_action('assessment_enforce', t0, outcome='error',
                             reason=self._derive_reason(p), sublevel='high',
                             level=logging.ERROR)
        else:
            self.logger.info("PRODOPS assessment_enforce done")

    # -- action stream --------------------------------------------------------

    def _log_action(self, action, t0=None, *, outcome='ok', subject_type='',
                    subject_key='', username='', sublevel='low',
                    live_default=False, message='', reason='',
                    level=logging.INFO, **counts):
        """Record one action in the epicprod action stream (AppLog via REST).

        The ops agent is out-of-process, so this posts the same record shape
        monitor_app.epicprod_logging.log_epicprod_action writes via the ORM:
        app_name='epicprod', instance 'ops-agent', structured extra_data with
        the event's declared sublevel (importance: which humans it
        reaches; authoritative, changed by changing the event) and its
        live_default RECOMMENDATION for the live stream (effective decision =
        SysConfig live override over the default). Pass the doer start time
        as t0 and the measured duration_ms is recorded — every sweep and
        timed operation reports its execution time to the log. Every non-ok
        outcome passes reason — the short failure cause (last stderr line,
        rc, or timeout note); it is stored in extra_data and appended to the
        message, so the why is exposed everywhere the record is read.
        Never raises; a failed post is logged and the action proceeds.
        """
        extra = {
            'action': str(action),
            'outcome': str(outcome),
            'sublevel': str(sublevel),
            'live_default': bool(live_default),
        }
        # The chain runner reads a step's outcome from the record the step
        # logged last, so a step needs no return contract.
        self._last_action = {'action': str(action), 'outcome': str(outcome),
                             'reason': str(reason or '')}
        if subject_type:
            extra['subject_type'] = str(subject_type)
        if subject_key:
            extra['subject_key'] = str(subject_key)
        if username:
            extra['username'] = str(username)
        if t0 is not None:
            extra['duration_ms'] = int((time.monotonic() - t0) * 1000)
        if reason:
            extra['reason'] = str(reason)[:300]
        for key, value in counts.items():
            if key not in ('action', 'subject_type', 'subject_key', 'username',
                           'outcome', 'duration_ms', 'sublevel', 'live_default',
                           'reason'):
                extra[key] = value
        if not message:
            if action == 'panda_task_operation' and counts.get('operation') == 'reassign':
                previous = counts.get('previous_site') or 'source unavailable'
                target = counts.get('site') or 'destination unavailable'
                state = {'unverified': 'pending', 'ok': 'completed',
                         'error': 'failed', 'timeout': 'timed out'}.get(outcome, outcome)
                message = f'Move {subject_key}: {previous} → {target}; {state}'
                if counts.get('summary'):
                    message += '; ' + str(counts['summary'])
            else:
                subject = f"{subject_type}:{subject_key}" if subject_key else ''
                message = ' '.join(x for x in (str(action), subject, str(outcome)) if x)
        if reason:
            message = f"{message} — {str(reason)[:300]}"
        try:
            resp = self._action_log_session.post(
                f"{MONITOR_HTTP_URL.rstrip('/')}/api/logs/",
                json={
                    'app_name': 'epicprod',
                    'instance_name': 'ops-agent',
                    'timestamp': datetime.now(timezone.utc).isoformat(),
                    'level': int(level),
                    'levelname': logging.getLevelName(int(level)),
                    'message': message,
                    'module': 'epicprod_ops_agent',
                    'funcname': str(action),
                    'lineno': 0,
                    'process': os.getpid(),
                    'thread': threading.get_ident(),
                    'extra_data': extra,
                },
                timeout=ACTION_LOG_TIMEOUT)
            resp.raise_for_status()
        except Exception as e:
            self.logger.warning(f"PRODOPS action log post failed ({action}): {e}")

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _derive_reason(p):
        """Short failure cause from a finished doer subprocess.

        A negative returncode means the doer was killed by a signal (an agent
        restart SIGTERMs in-flight doers) and its stderr cannot explain that.
        Otherwise prefer the last stderr line that states an error over
        trailing bootstrap/INFO noise, then the last line, then the bare rc.
        """
        if p.returncode < 0:
            try:
                signame = signal.Signals(-p.returncode).name
            except ValueError:
                signame = str(-p.returncode)
            return f"killed by signal {signame}"
        stderr = (p.stderr or "").strip()
        if not stderr:
            return f"rc={p.returncode}"
        lines = stderr.splitlines()
        for line in reversed(lines):
            if any(tok in line for tok in ('ERROR', 'CRITICAL', 'FATAL',
                                           'Error:', 'Exception')):
                return line.strip()
        return lines[-1].strip()

    def _mark_error(self, jobdir, reason):
        """Record a failed fetch in the cache dir (attempt count + reason) so the
        web view can surface it and stop auto-retrying past the cap."""
        try:
            os.makedirs(jobdir, exist_ok=True)
            path = os.path.join(jobdir, ERROR_MARKER)
            attempts = 0
            if os.path.isfile(path):
                try:
                    with open(path) as f:
                        attempts = int(json.load(f).get("attempts", 0))
                except (ValueError, OSError):
                    attempts = 0
            with open(path, "w") as f:
                json.dump({"attempts": attempts + 1, "last_error": reason,
                           "ts": datetime.now(timezone.utc).isoformat()}, f)
        except OSError as e:
            self.logger.error(f"PRODOPS could not write {ERROR_MARKER} in {jobdir}: {e}")


def main():
    agent = EpicProdOpsAgent()
    agent.run()
    # A deliberate bus 'shutdown' exits with the sentinel so systemd does not
    # restart it; any other exit is a failure and is restarted (burst-capped).
    sys.exit(EXIT_DELIBERATE if agent._deliberate else 0)


if __name__ == "__main__":
    main()
