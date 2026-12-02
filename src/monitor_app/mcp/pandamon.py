"""
PanDA Monitor MCP tools — thin wrappers over panda.queries.

Each tool registers with the MCP server, provides an LLM-oriented docstring,
and delegates to the synchronous query function via sync_to_async.
"""

from asgiref.sync import sync_to_async
from ai.assessments import ai_content_retrieval_guidance
from monitor_app.epicprod_inventory import diagnosis_for_study_data
from monitor_app.mcp import mcp
from monitor_app.mcp.common import requires_authority
from monitor_app.panda import queries


def _ai_content_for_panda_task(jeditaskid):
    if not jeditaskid:
        return ai_content_retrieval_guidance({})
    from pcs.models import PandaTasks
    row = PandaTasks.objects.filter(jedi_task_id=jeditaskid).first()
    return ai_content_retrieval_guidance(row.metadata if row else {})


def _list_tasks_sync(**kwargs):
    result = queries.list_tasks(**kwargs)
    if result.get('error'):
        return result
    taskid = kwargs.get('taskid')
    if taskid:
        for task in result.get('tasks') or []:
            task['ai_content'] = _ai_content_for_panda_task(task.get('jeditaskid'))
    return result


def _get_queue_sync(panda_queue):
    result = queries.get_queue(panda_queue=panda_queue)
    if result.get('error'):
        return result
    from monitor_app.models import PandaQueue
    row = PandaQueue.objects.filter(queue_name=panda_queue).first()
    result['ai_content'] = ai_content_retrieval_guidance(row.metadata if row else {})
    return result


def _study_job_sync(pandaid):
    # Batch-layer reasons are stored cut to a length, so this surface —
    # the one used to assess a failure — reads the condor event log and
    # reports them whole (queries.condor_log_events).
    result = queries.study_job(pandaid=pandaid, include_batch_reason='fetch')
    # 'fetch' rather than True: a tool call may reach the harvester's log
    # host for a job captured before the store existed. A page may not.
    if result.get('error'):
        return result
    from monitor_app.models import EpicProdJob
    row = EpicProdJob.objects.filter(pandaid=pandaid).first()
    result['epicprod_diagnosis'] = diagnosis_for_study_data(
        result, epicprod_job=row, fetch_logs=True)
    result['ai_content'] = ai_content_retrieval_guidance(row.data if row else {})
    return result


@mcp.tool()
async def panda_list_jobs(
    days: int = 7,
    status: str = None,
    username: str = None,
    site: str = None,
    taskid: int = None,
    reqid: int = None,
    limit: int = None,
    before_id: int = None,
) -> dict:
    """
    List PanDA jobs from the ePIC production database with summary statistics.

    Returns jobs in reverse time order (newest first) with cursor-based pagination.
    Use before_id to page through results: pass the last pandaid from the previous
    call to get the next batch.

    For a quick overview without individual records, use panda_get_activity instead.
    For error diagnostics on failed jobs, use panda_diagnose_jobs instead.

    Args:
        days: Time window in days (default 7). Jobs with modificationtime within this window.
        status: Filter by jobstatus (e.g. 'failed', 'finished', 'running', 'activated').
        username: Filter by job owner (produsername). Supports SQL LIKE with %.
        site: Filter by computing site (computingsite). Supports SQL LIKE with %.
        taskid: Filter by JEDI task ID (jeditaskid).
        reqid: Filter by request ID.
        limit: Maximum jobs to return. An explicit value is always honored.
            Default: 200, or the complete task population when taskid is given.
        before_id: Pagination cursor — return jobs with pandaid < this value.

    Returns:
        summary: Job counts by status for the full query (not just this page).
        jobs: List of job records with key fields. Each job includes
            destinationse — the destination storage element (Rucio SE) where
            output files are written, looked up from the files table.
        pagination: {before_id, has_more, next_before_id} for incremental pulling.
        total_in_window: Total jobs matching filters in the time window.
    """
    return await sync_to_async(queries.list_jobs)(
        days=days, status=status, username=username, site=site,
        taskid=taskid, reqid=reqid, limit=limit, before_id=before_id,
    )


@mcp.tool()
async def panda_diagnose_jobs(
    days: int = 7,
    username: str = None,
    site: str = None,
    taskid: int = None,
    reqid: int = None,
    error_component: str = None,
    limit: int = None,
    before_id: int = None,
) -> dict:
    """
    Diagnose failed and faulty PanDA jobs with full error details.

    Pulls only jobs in failed/cancelled/closed status with non-zero error codes.
    Returns all 7 error component fields (pilot, executor, DDM, brokerage,
    dispatcher, supervisor, taskbuffer) plus transformation exit code, distilled
    into a structured errors list per job.

    Use this after panda_list_jobs shows failures you want to understand.

    Args:
        days: Time window in days (default 7).
        username: Filter by job owner (produsername). Supports SQL LIKE with %.
        site: Filter by computing site. Supports SQL LIKE with %.
        taskid: Filter by JEDI task ID.
        reqid: Filter by request ID.
        error_component: Filter to jobs with errors in this component
                         (pilot, executor, ddm, brokerage, dispatcher, supervisor, taskbuffer).
        limit: Maximum jobs to return. An explicit value is always honored.
            Default: 500, or the complete task population when taskid is given.
        before_id: Pagination cursor — return jobs with pandaid < this value.

    Returns:
        error_summary: Counts by error component and top error codes.
        jobs: Failed jobs with full error details and structured errors list.
        pagination: {before_id, has_more, next_before_id} for incremental pulling.
    """
    return await sync_to_async(queries.diagnose_jobs)(
        days=days, username=username, site=site, taskid=taskid,
        reqid=reqid, error_component=error_component,
        limit=limit, before_id=before_id,
    )


@mcp.tool()
async def panda_list_tasks(
    days: int = 7,
    status: str = None,
    username: str = None,
    taskname: str = None,
    reqid: int = None,
    workinggroup: str = None,
    taskid: int = None,
    processingtype: str = None,
    limit: int = 500,
    before_id: int = None,
) -> dict:
    """
    List JEDI tasks from the ePIC production database with summary statistics.

    Tasks are higher-level units than jobs — each task spawns one or more jobs.
    Returns tasks in reverse ID order (newest first) with cursor-based pagination.

    Args:
        days: Time window in days (default 7). Tasks with modificationtime within this window.
        status: Filter by task status (e.g. 'done', 'failed', 'running', 'ready', 'broken', 'aborted').
        username: Filter by task owner. Supports SQL LIKE with %.
        taskname: Filter by task name — substring match (a fragment such as
            a campaign name matches); % wildcards are honored as given.
        reqid: Filter by request ID.
        workinggroup: Filter by working group (e.g. 'EIC', 'Rubin'). NULL for iDDS automation tasks.
        taskid: Filter by specific JEDI task ID (jeditaskid).
        processingtype: Filter by processing type (e.g. 'epicproduction'). Supports SQL LIKE with %.
        limit: Maximum tasks to return (default 500).
        before_id: Pagination cursor — return tasks with jeditaskid < this value.

    Returns:
        summary: Task counts by status for the full query (not just this page).
        tasks: List of task records. Each task includes native JEDI fields
            (status, failurerate, progress, taskname, username, workinggroup,
            processingtype, errordialog, creationdate, modificationtime, ...)
            PLUS aggregated per-task job counts:
              - nactive: jobs in non-terminal states (running, activated,
                starting, holding, transferring, merging, ...)
              - nfinished: jobs with jobstatus='finished'
              - nfailed: jobs with jobstatus='failed'
            Cancelled and closed jobs are deliberately NOT counted —
            operator-facing summaries should surface what operators don't
            already know (operators know when they cancel).
            failurerate is pre-computed at the file level; the
            nfailed/nfinished/nactive triple is job-level. Prefer
            failurerate when present; the job counts are useful for naming
            specific failing tasks (failures tend to correlate to a task
            by software or by running site).
        pagination: {before_id, has_more, next_before_id} for incremental pulling.
        total_in_window: Total tasks matching filters in the time window.
        When taskid is provided, matching task records also include
        `ai_content`. If `ai_content.available` is true, retrieve assessment
        rows by calling `ai_content.retrieval.tool` with
        `ai_content.retrieval.arguments`.
    """
    return await sync_to_async(_list_tasks_sync)(
        days=days, status=status, username=username, taskname=taskname,
        reqid=reqid, workinggroup=workinggroup, taskid=taskid,
        processingtype=processingtype, limit=limit, before_id=before_id,
    )


def _window_time(text):
    """An ISO-8601 window bound as an aware datetime; a time without an
    offset is Eastern Time, the time the assessment prompt cites."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if not text:
        return None
    value = datetime.fromisoformat(str(text).strip().replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo('America/New_York'))
    return value


@mcp.tool()
async def panda_error_summary(
    days: int = 10,
    ended_after: str = None,
    ended_before: str = None,
    username: str = None,
    site: str = None,
    destinationse: str = None,
    taskid: int = None,
    error_source: str = None,
    status: str = 'failed,cancelled',
    limit: int = 20,
) -> dict:
    """
    Aggregate error summary across failed PanDA jobs, ranked by frequency.

    Extracts non-zero errors from all 7 error components (pilot, executor, DDM,
    brokerage, dispatcher, supervisor, taskbuffer) across faulty jobs,
    groups by (component, code, diagnostic), and ranks by occurrence count.

    By default the summary covers failed and cancelled jobs and EXCLUDES
    closed jobs: closed marks jobs the PanDA server disposed of for its own
    workflow reasons (pending expiry, rebrokerage, task-done kills) — by
    design not actual errors. The excluded population stays visible in
    status_counts; pass status='failed,cancelled,closed' to include it,
    or status='closed' to study a disposal storm by itself.

    Unlike panda_diagnose_jobs (per-job detail), this tool gives the big picture:
    "What are the most common errors and who do they affect?"

    Args:
        days: Time window in days by modification time (default 10). Ignored
            when the exact window below is given.
        ended_after: With ended_before, an exact window on job end time:
            jobs that ended after this instant. ISO-8601; a time without an
            offset is Eastern Time. Bound an incident from the Snapper
            errors series, then aggregate exactly that window here.
        ended_before: The window's end, inclusive; required with ended_after.
        username: Filter by job owner (produsername). Supports SQL LIKE with %.
        site: Filter by computing site (computingsite). Supports SQL LIKE with %.
        destinationse: Filter by destination storage element — the Rucio SE where
            output files are written, located at a site. Supports SQL LIKE with %.
        taskid: Filter by JEDI task ID.
        error_source: Filter to errors from one component
                      (pilot, executor, ddm, brokerage, dispatcher, supervisor, taskbuffer).
        status: Terminal state(s) to include, one of failed/cancelled/closed
            or a CSV of them (default 'failed,cancelled').
        limit: Maximum error patterns to return (default 20).

    Returns:
        total_errors: Total error occurrences across all components.
        status_counts: Per terminal state, the window's totals with NO
            status restriction applied — closed disposal storms show
            here even when the status filter excludes them.
        errors: Ranked list of error patterns, each with:
            error_source, error_code, error_diag, count,
            task_count, users, sites, destination_sites, site_counts,
            task_counts, site_task_counts, representative_pandaids, multi_site.
            A compute site is an execution location, not causal attribution.
            Before assigning cause, inspect a representative_pandaid from the
            exact pattern with panda_study_job and use its structured
            epicprod_diagnosis.
    """
    if bool(ended_after) != bool(ended_before):
        return {'error': 'ended_after and ended_before are given together; '
                         'use days for a window ending now'}
    return await sync_to_async(queries.error_summary)(
        days=days, username=username, site=site,
        destinationse=destinationse,
        taskid=taskid, error_source=error_source, status=status,
        limit=limit,
        ended_after=_window_time(ended_after),
        ended_before=_window_time(ended_before),
    )


@mcp.tool()
async def panda_get_activity(
    days: int = 1,
    username: str = None,
    site: str = None,
    workinggroup: str = None,
) -> dict:
    """
    Pre-digested overview of PanDA activity. No individual job/task records.

    Use this first to answer "What is PanDA doing?" before drilling into
    panda_list_jobs or panda_list_tasks for individual records.

    Args:
        days: Time window in days (default 1).
        username: Filter by job owner (produsername). Supports SQL LIKE with %.
        site: Filter by computing site (computingsite). Supports SQL LIKE with %.
        workinggroup: Filter tasks by working group (e.g. 'EIC').

    Returns:
        jobs: {total, by_status, by_user, by_site, closed_not_counted} —
            aggregate counts only. Closed jobs (never run; disposed of by
            JEDI when a task was reassigned or its unstarted jobs
            regenerated) are in none of the counts; their number is
            closed_not_counted. Ask panda_list_jobs(status='closed') for them.
        tasks: {total, by_status, by_user} — aggregate counts only.
        filters: Applied filter values.
    """
    return await sync_to_async(queries.get_activity)(
        days=days, username=username, site=site, workinggroup=workinggroup,
    )


@mcp.tool()
async def panda_list_queues(
    vo: str = None,
    status: str = None,
    state: str = None,
    search: str = None,
) -> dict:
    """
    List PanDA compute queues with configuration summary.

    Shows available queues from the PanDA schedconfig registry. Each queue
    represents a compute endpoint where jobs can be submitted.

    Args:
        vo: Filter by Virtual Organisation (e.g. 'eic', 'atlas', 'osg', 'lsst').
            Use 'eic' for ePIC experiment queues.
        status: Filter by queue status (e.g. 'online', 'brokeroff', 'offline').
        state: Filter by queue state (e.g. 'ACTIVE').
        search: Search queue name (case-insensitive, supports partial match).
                Example: 'Perlmutter' to find all NERSC Perlmutter queues.

    Returns:
        queues: List of queue summaries with status, VO, resource type, region, etc.
        count: Number of queues matching filters.
    """
    return await sync_to_async(queries.list_queues)(
        vo=vo, status=status, state=state, search=search,
    )


@mcp.tool()
async def panda_get_queue(
    panda_queue: str,
) -> dict:
    """
    Get full configuration for a single PanDA queue.

    Returns the complete schedconfig for a queue including container options,
    copy tools, storage endpoints, CE endpoints, resource limits, and all
    operational parameters.

    Args:
        panda_queue: The queue name (e.g. 'NERSC_Perlmutter_epic').

    Returns:
        queue: Full configuration dict with all parameters.
        ai_content: Availability flag, ids, and exact retrieval tool/arguments
            for append-only AI assessments linked to the local queue/site record.
    """
    return await sync_to_async(_get_queue_sync)(panda_queue=panda_queue)


@mcp.tool()
async def panda_resource_usage(
    days: int = 30,
    site: str = None,
    username: str = None,
    taskid: int = None,
    start_time: str = None,
    end_time: str = None,
    bucket: str = None,
    execute_sites: bool = False,
) -> dict:
    """
    Aggregate resource usage (core-hours) for finished PanDA jobs.

    Core-hour metrics:
    - allocated_core_hours: cores × wall time of every job that ran, finished
      or failed; a failed job holds its allocation like any other.
    - used_core_hours: CPU consumed by finished jobs, the CPU that produced
      results. Efficiency is used over allocated, so failures count against it.
      An Event Service job's PanDA CPU time covers the pilot alone, so its
      used core-hours are its allocation times the harness's measured
      saved-processing share; es_jobs counts those jobs and es_unmeasured
      the ones not yet measured, which keep PanDA's CPU time.
    - failed_core_hours: the allocation held by failed jobs (wasted), less
      the saved processing of failed Event Service jobs.

    job_count counts finished jobs; failed_count counts jobs ending 'failed'
    in the window by endtime (a failed job that never started holds no
    allocation). Queue/waiting time is excluded throughout.

    Args:
        days: Time window in days ending at end_time (default 30). Used when
              start_time is not supplied.
        site: Filter by computing site (computingsite). Supports SQL LIKE with %.
              Example: 'NERSC_Perlmutter%' for all Perlmutter queues.
        username: Filter by job owner (produsername). Supports SQL LIKE with %.
        taskid: Filter by JEDI task ID.
        start_time: Optional ISO-8601 start timestamp, inclusive.
        end_time: Optional ISO-8601 end timestamp, exclusive. Defaults to now.
        bucket: Optional time-series bin: 'day' or 'week'.
        execute_sites: With bucket, also split the OSG pool queue(s) (CRIC
              catchall osgpool=true) by execute site: the glidein site the
              pilot reports on each job record (destinationsite), or the
              worker-node host's site for older records. The OSG pool is
              one PanDA queue spanning many sites; no other queue gets a
              breakdown.

    Returns:
        totals: {job_count, allocated_core_hours, used_core_hours, wall_hours,
                 failed_count, failed_core_hours}
        by_site: Breakdown by computing site, sorted by allocated_core_hours.
        by_user: Breakdown by job owner, sorted by allocated_core_hours.
        series: Site breakdown per day/week when bucket is supplied.
        execute_series: Per-bucket metrics per (computing site, execute site)
                 when execute_sites is set; execute_sites maps each such
                 computing site to its execute sites, largest first.
        window: Exact start, end, bucket, and time field used.
    """
    return await sync_to_async(queries.resource_usage)(
        days=days, site=site, username=username, taskid=taskid,
        start_time=start_time, end_time=end_time, bucket=bucket,
        execute_sites=bool(execute_sites),
    )


@mcp.tool()
async def panda_study_job(
    pandaid: int,
) -> dict:
    """
    Deep study of a single PanDA job — full record, files, errors, log URLs,
    and ePIC production diagnosis.

    Gathers everything available from the database for a single job:
    - Full job record with all error fields and resource usage
    - Associated files from filestable4 (input, output, log)
    - Harvester worker info with condor log URLs
    - Parent task context (name, status, error dialog)
    - Structured error extraction across all 7 components
    - ePIC production diagnosis from app inventory, including parsed phase,
      failure summary, and payload-log timeline when available

    Use this after panda_diagnose_jobs identifies a failed job you want to
    understand in detail. Check `epicprod_diagnosis.available` first; when true,
    prefer `epicprod_diagnosis.phase` and `failure_summary` for the
    production-facing failure explanation before falling back to PanDA pilot
    diagnostics. This matters for ePIC payload-managed data workflows where
    JLab Rucio input/output failures are visible in payload logs rather than
    PanDA-managed file tables. Returns log URLs for manual inspection even when
    programmatic log retrieval is not yet available.

    Args:
        pandaid: The PanDA job ID to study (required).

    Returns:
        job: Full job record (null fields stripped) with structured errors list.
        files: All associated files (log, output, input) with lfn, guid, scope, status.
        log_urls: URLs for pilot stdout, stderr, batch log (require CILogon auth).
        log_file: Log tarball metadata if registered (lfn, guid, scope for rucio retrieval).
        harvester: Condor worker details if available.
        batch_record: {source, events} — the batch system's own account,
            read from the harvester's condor event log, every event that
            carries detail, in order, with its text as written. Every
            reason PanDA stores is cut to a column width (harvester to
            256, superrordiag 250, taskbuffererrordiag 300) and the cut
            falls at a character count, so what is lost is the end of
            the message, which is where batch systems put the error.
            Prefer this over the diag fields for any batch-layer claim,
            and compare the two before concluding. An `error` here means
            the log could not be read, so the stored diag is all there
            is and is known to be incomplete.
        task: Parent JEDI task context, with eventservice and splitrule.
        event_service: Only for an Event Service job (eventservice flag
            set). flavor_name (consumer, merge, cloned consumer, ...);
            events_per_range from the task's split rule; ranges — the
            job's jedi_events rows keyed by task and jobset: total rows,
            distinct ranges, consumers, events_requested, events_done,
            counts by range status (ready, sent, running, finished,
            cancelled, discarded, done, failed, fatal, merged, ...) with
            attempts left, and the rows under a cap, each with the
            pilot-form range id task-jobset-file-process-attempt; verdict
            — the es_* substatus and the taskbuffer code 111-126 with its
            meaning, e.g. 125 no ES queues available for new consumers
            (a std jobseed queue never receives a new consumer).
        monitor_url: Link to PanDA monitoring page.
        epicprod_diagnosis: {available, phase, failure_summary, timeline,
            last_refreshed_at, guidance}. Use this for the production-facing
            phase of failed ePIC jobs.
        ai_content: Availability flag, ids, and exact retrieval tool/arguments
            for append-only AI assessments linked to the local job record.
    """
    return await sync_to_async(_study_job_sync)(pandaid=pandaid)


@mcp.tool()
async def panda_harvester_workers(
    site: str | None = None,
    hours: int = 1,
) -> dict:
    """
    Harvester workers (pilots) at the ePIC queues, read directly from
    PanDA's harvester_workers table.

    Two separate readings; never add one to the other:
    - now: the workers that exist at this moment. A 'submitted' worker is
      waiting in the batch system and runs nothing yet; a 'running' one
      runs. At a push-mode queue each submitted worker holds a PanDA job
      bound to it, which PanDA shows as 'starting'.
    - window: the last `hours`: workers submitted, started and ended, the
      ended ones by final state. A 'finished' worker is a batch job that
      ended normally; it is not a finished PanDA job, and says nothing
      about whether its jobs succeeded. jobs_bound_to_ended is the number
      of PanDA jobs those workers carried.

    Args:
        site: A queue (computingsite), e.g. 'UM_GREX_PanDA_1'; SQL LIKE
            with %. Default: every queue.
        hours: The window in hours (default 1, at most 168).

    Returns:
        summary: One line stating both readings.
        now: workers, by_status, cores_by_status, by_site (status counts
            per queue), by_resourcetype.
        window: hours, from, to, submitted, started, ended,
            ended_by_status, jobs_bound_to_ended, by_site (submitted,
            started, ended by status per queue), ended_by_resourcetype.
        source: Where the counts come from.
    """
    from monitor_app.workers import worker_counts

    try:
        counts = await sync_to_async(worker_counts)(site=site, hours=hours)
    except Exception as e:
        return {"error": f"PanDA harvester_workers read failed: {e}"}
    now, window = counts['now'], counts['window']
    where = f" at {site}" if site else " across the ePIC queues"
    ended = ', '.join(f"{n} {s}" for s, n in sorted(window['ended_by_status'].items()))
    return {
        "summary": (
            f"Now{where}: {now['by_status'].get('submitted', 0)} workers waiting "
            f"to start, {now['by_status'].get('running', 0)} running "
            f"({now['workers']} in all). Last {window['hours']}h: "
            f"{window['submitted']} submitted, {window['started']} started, "
            f"{window['ended']} ended" + (f" ({ended})" if ended else "") + "."
        ),
        "now": now,
        "window": window,
        "source": "PanDA database, harvester_workers (direct read)",
    }


@mcp.tool()
async def panda_segfault_catalog(
    status: str = None,
    class_hint: str = None,
    limit: int = 50,
) -> dict:
    """
    The segfault catalog: payload crash signatures in ePIC production
    (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md), as the catalog page shows
    them, from the monitor's own record (no PanDA query).

    When Torre asks for segfault status or what to do: answer with clear
    statements (what is established, what was decided, what was done) and
    action proposals as questions, each with a recommended answer that a
    yes settles; do what needs no decision of his without asking; never
    make him ask where things stand (SEGFAULT_DIAGNOSIS.md, Production
    disposition).

    A crash signature groups the failed jobs whose payload died on a signal
    (transexitcode 139 SIGSEGV, 134 SIGABRT, 135 SIGBUS, 136 SIGFPE) by
    exit code and PanDA task, promoted to trace level when the crashing
    frame is known. The class is read from the record: storm (a fixed time
    to death across many nodes, one deterministic cause), configuration_dead
    (every job crashes), sparse (a few crashes at varying times, where
    event-dependent crashes live), abort (exit 134), mixed (look closer).
    Rebuilt nightly by the catalog sync from the crash inventory.

    Args:
        status: Filter by signature status (new, digging, traced,
            reproducing, reproduced, not_reproduced, diagnosed, handed_off,
            fixed, accepted).
        class_hint: Filter by class (storm, configuration_dead, sparse,
            abort, mixed).
        limit: Maximum signatures, crashes descending (default 50).

    Returns:
        class_counts: Signatures per class over the whole catalog.
        total_count: Signatures matching the filters.
        signatures: Each with key, class, exit_code, signal_name, task_ids,
            task_names, configuration (PCS task, campaign, container image,
            detector and payload version), crashes, rate (crashes over the
            task's finished plus failed jobs), minutes_p10/minutes_p50 (time
            to death), sites, hosts, rows_lost/events_lost (crashed rows
            with no delivered output, when known), stages, status,
            trace_status, first_seen, last_seen. Detail and the crashed
            jobs: panda_segfault_signature(key).
        monitor_url: The catalog page.
    """
    from monitor_app.segfaults import catalog

    def _work():
        rows, counts = catalog(status=status, class_hint=class_hint, limit=limit)
        return {
            'class_counts': counts,
            'total_count': len(rows),
            'signatures': rows,
            'monitor_url': '/swf-monitor/panda/segfaults/',
        }
    return await sync_to_async(_work)()


@mcp.tool()
async def panda_segfault_signature(key: str, jobs_limit: int = 50) -> dict:
    """
    One crash signature of the segfault catalog with its tasks,
    configuration, sites, loss, trace, reproductions, verdict and the
    crashed jobs behind it (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md).

    Args:
        key: The signature key from panda_segfault_catalog, e.g.
            'exit139:task38661'.
        jobs_limit: Crashed jobs to include, latest first (default 50).

    Returns:
        The signature's fields as on its detail page, plus tasks_detail
        (per task: crashes, finished, failed, first and last seen), trace
        (program, stage, frames, source job, trace_status), reproduction
        runs, verdict, assessment_ids, package, jobs_total and jobs (each
        with pandaid, jeditaskid, seq, row, site, host, minutes, maxrss_mb,
        stage, endtime; study one with panda_study_job). Or {'error': ...}
        when the key is unknown.
    """
    from monitor_app.segfaults import signature_detail

    def _work():
        detail = signature_detail(key, jobs_limit=jobs_limit)
        if detail is None:
            return {'error': f'no crash signature {key}'}
        detail['monitor_url'] = f'/swf-monitor/panda/segfaults/{key}/'
        return detail
    return await sync_to_async(_work)()


@mcp.tool()
async def panda_segfault_findings() -> dict:
    """
    The segfault findings: the curated reading of the segfault catalog, one
    entry per crashing frame (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md,
    Findings), joined live to the catalog for the crashes, tasks and loss.

    Returns:
        findings: Each with fid (the permanent id, f-8, drawn once when
            the finding is written; the list is newest first by it),
            name (the frame's catalog key), date, frame,
            stage, title, what (the reading, with its sources), sources
            (label, url), class, action (what production does), standing
            (open, fix named, fixed, accepted), fix, notes, model_reading
            (true when the entry is an LLM study's reading not yet checked
            against its source), detector_components, detector_point and
            detector_geometry (where in the detector the finding lies: DD4hep
            detector names, a point in DD4hep global coordinates in mm, the
            geometry), detector_where (the same as one line), updated_by,
            updated_at, signatures (the catalog entries with their counts),
            crashes, tasks, rows_lost, events_lost.
        monitor_url: The findings page.
    """
    from monitor_app.segfaults import findings

    def _work():
        entries, error = findings()
        return {'findings': entries, 'error': error or None,
                'monitor_url': '/swf-monitor/panda/segfaults/findings/'}
    return await sync_to_async(_work)()


@mcp.tool()
@requires_authority
async def panda_segfault_finding_set(
    name: str,
    title: str = None,
    what: str = None,
    date: str = None,
    frame: str = None,
    stage: str = None,
    class_hint: str = None,
    action: str = None,
    standing: str = None,
    fix: str = None,
    notes: str = None,
    sources: list = None,
    signatures: list = None,
    model_reading: bool = None,
    detector_components: list = None,
    detector_point: dict = None,
    detector_geometry: str = None,
    changed_by: str = 'mcp',
) -> dict:
    """
    Create or update a segfault finding: the curated reading of one
    crashing frame (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md, Findings).
    The store is versioned: every substantive change keeps the previous
    version stamped with changed_by, and each write is a
    segfault_finding_set action.

    Args:
        name: The frame's catalog key, the trace-level entry's where one
            exists (e.g. 'exit139:frame:0bb3bb652dac'); the finding's identity.
        title: One line naming the crash.
        what: The reading: what the crash is and its cause, citing sources.
        date: The finding's date (YYYY-MM-DD).
        frame: The crashing frame as the trace names it.
        stage: simu or reco.
        class_hint: The class as read (e.g. 'software defect, event-shaped in effect').
        action: What production does about it.
        standing: open | fix named | fixed | accepted.
        fix: The image, release or commit that fixes it.
        notes: Anything else, e.g. the study and its check.
        sources: [{label, url}] the claims trace to.
        signatures: The catalog keys the finding explains (default: name).
        model_reading: True when the entry is an LLM study's reading not
            yet checked against its source; cleared by whoever checks it.
        detector_components: Where in the detector the finding lies, for
            the ePIC detector model: DD4hep top-level detector names from
            the epic compact files (e.g. ['BeamPipeB0']), each optionally
            with a volume path below it ('BeamPipeB0/v_pipe_7').
        detector_point: A point in DD4hep global coordinates, millimetres:
            {'x': ..., 'y': ..., 'z': ...}, an unknown axis null.
        detector_geometry: The geometry the names and point refer to
            (e.g. 'epic 26.07.3 epic_craterlake').
        changed_by: Who writes (the version stamp).

    Returns:
        name, created, version count, and the finding as stored.
    """
    from monitor_app.segfaults import set_finding

    def _work():
        fields = {}
        for key, value in (('title', title), ('what', what), ('date', date), ('frame', frame),
                           ('stage', stage), ('class', class_hint), ('action', action),
                           ('standing', standing), ('fix', fix), ('notes', notes),
                           ('sources', sources), ('signatures', signatures),
                           ('model_reading', model_reading),
                           ('detector_components', detector_components),
                           ('detector_point', detector_point),
                           ('detector_geometry', detector_geometry)):
            if value is not None:
                fields[key] = value
        if not fields:
            return {'error': 'nothing to set'}
        try:
            entry, created = set_finding(name, fields, changed_by)
        except ValueError as exc:
            return {'error': str(exc)}
        return {'name': name, 'created': created, 'versions': entry.versions.count(),
                'title': entry.title, 'standing': entry.status, 'data': entry.data}
    return await sync_to_async(_work)()


@mcp.tool()
@requires_authority
async def panda_segfault_delegate(
    finding: str,
    delegate: str,
    ask: str,
    delegated_by: str = 'mcp',
) -> dict:
    """
    Delegate a segfault finding to a person or a delegate group outside the
    operations team (swf-epicprod docs/SEGFAULT_DELEGATION.md). Delegating
    is an operator decision: an LLM session delegates only on its
    operator's word, and may recommend a delegation in a reading instead.
    The delegation is kept on the finding, versioned, and is a
    segfault_delegated action.

    Args:
        finding: The finding's name (its catalog key) or number (f-23).
        delegate: An epicprod account name, or a group of the registry
            (SysConfig segfault_delegate_groups).
        ask: What the delegate is asked to do, in one or two sentences.
        delegated_by: The operator who delegates (a signed-in caller is
            recorded as themselves).

    Returns:
        The delegation (id, delegate, kind, ask, by, at, state, replies)
        with its finding and fid, or {'error': ...}.
    """
    from monitor_app.mcp.common import CALLER
    from monitor_app.segfaults import delegate_finding

    def _work():
        try:
            return delegate_finding(finding, delegate, ask, CALLER.get() or delegated_by)
        except ValueError as exc:
            return {'error': str(exc)}
    return await sync_to_async(_work)()


@mcp.tool()
@requires_authority
async def panda_segfault_delegation_reply(
    finding: str,
    delegation_id: str,
    state: str,
    text: str = '',
    replied_by: str = 'mcp',
) -> dict:
    """
    Reply to an open segfault delegation as its delegate: accept it, answer
    it, or return it (swf-epicprod docs/SEGFAULT_DELEGATION.md). Only the
    delegate, or a convener or member of the delegated group, may reply.
    Each reply is a segfault_delegation_answered action.

    Args:
        finding: The finding's name or number (f-23).
        delegation_id: The delegation's id, from panda_segfault_delegations.
        state: accepted, answered or returned.
        text: The reply; required to answer or return.
        replied_by: Who replies (a signed-in caller is recorded as
            themselves).

    Returns:
        The delegation as it now stands, with its finding and fid, or
        {'error': ...}.
    """
    from monitor_app.mcp.common import CALLER
    from monitor_app.segfaults import reply_delegation

    def _work():
        try:
            return reply_delegation(finding, delegation_id, state, text, CALLER.get() or replied_by)
        except ValueError as exc:
            return {'error': str(exc)}
    return await sync_to_async(_work)()


@mcp.tool()
async def panda_segfault_delegations(person: str = None, open_only: bool = False) -> dict:
    """
    The segfault delegations: findings asked of people and groups outside
    the operations team, open ones first (swf-epicprod
    docs/SEGFAULT_DELEGATION.md).

    Args:
        person: Only the delegations to this epicprod account or to a
            group that lists it.
        open_only: Only those delegated or accepted, not yet answered or
            returned.

    Returns:
        delegations (each with id, delegate, kind, ask, by, at, state,
        replies, finding, fid, title) and groups (the registry).
    """
    from monitor_app.segfaults import delegate_groups, delegations

    def _work():
        return {'delegations': delegations(person=person, open_only=open_only),
                'groups': delegate_groups()}
    return await sync_to_async(_work)()


@mcp.tool()
@requires_authority
async def panda_segfault_reproduce(
    key: str,
    pandaid: int = None,
    queues: list = None,
    requested_by: str = 'mcp',
) -> dict:
    """
    Request the reproduction of a crash signature: the crashed row run
    again as one payload canary per queue, the production queue where the
    crash happened and a second production-class queue (UM_GREX_PanDA_1,
    or BNL_OSG_EPIC_PROD_1 for a crash at GREX), which together settle the
    outcome (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md, Reproduction). The
    reference queue BNL_NPPS_GPU, one slot with known conditions, is named
    in ``queues`` only when the reading needs the host (a memory ceiling, a
    core dump, a stall watched live); it then carries the production
    queue's memory limit. A memory signature (class memory, key
    'memory:task<N>[:stage]') is reproduced by default on the production
    queue at the task's own request and on the reference queue with no
    limit, where the row runs to its end and its peak memory and growth
    are measured. The request is recorded on the signature as it
    is sent and appears on the runs page (/panda/segfaults/reproductions/)
    within a minute, which is how a session that takes an item from the
    nightly notice claims it: check the signature's attempts
    (panda_segfault_signature) before requesting, so two sessions never
    submit the same row.

    Args:
        key: The signature key, e.g. 'exit139:task38971'.
        pandaid: The crashed job to rerun (default: the representative
            with a resolved row).
        queues: The queues to run on (default: the production queue and
            the second queue, or the reference queue for a memory
            signature; add 'BNL_NPPS_GPU' for the reference run).
        requested_by: Who requests (recorded on the signature and the
            action stream).

    Returns:
        key, the plan (job, row, task, queues) and the request entries
        recorded, or {'error': ...} when the run cannot be formed.
    """
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.models import CrashSignature
    from monitor_app.segfaults import REFERENCE_QUEUE, reproduce, reproduction_plan

    def _work():
        sig = CrashSignature.objects.filter(key=key).first()
        if sig is None:
            return {'error': f'no crash signature {key}'}
        try:
            plan = reproduction_plan(sig, pandaid)
        except ValueError as e:
            return {'error': str(e)}
        chosen = [q for q in (queues or []) if q] or plan['default_queues']
        chosen = list(dict.fromkeys(chosen))
        # A memory reproduction measures the row, so no run is limited.
        mem_limits = {q: (plan['maxrss_mb'] if q == REFERENCE_QUEUE and not plan['memory'] else None)
                      for q in chosen}
        try:
            entries = reproduce(sig, plan['pandaid'], chosen, mem_limits, requested_by)
        except (ValueError, RuntimeError) as e:
            return {'error': str(e), 'plan': plan}
        log_epicprod_action('mcp', 'segfault_reproduce', subject_type='crash_signature',
                            subject_key=key, username=requested_by, sublevel='normal',
                            live_default=False,
                            message=f"segfault_reproduce {key}: job {plan['pandaid']} on "
                                    f"{', '.join(chosen)}"[:300], queues=len(chosen))
        return {'key': key, 'plan': plan, 'queues': chosen, 'requests': entries}
    return await sync_to_async(_work)()
