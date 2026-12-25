# API Reference Guide

Complete reference for the swf-monitor REST API and WebSocket services.

## API Documentation

The API is documented using OpenAPI (Swagger). View interactive documentation:

* **Swagger UI**: `https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/schema/swagger-ui/`
* **ReDoc**: `https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/schema/redoc/`

## Database Schema

Auto-generated schema diagram: **[testbed-schema.dbml](../testbed-schema.dbml)**

### Core Models

The system uses Django models to track agents, runs, data files, and messaging:

- **SystemAgent**: Agent instances with status and heartbeat tracking
- **AppLog**: Centralized logging from all agents and services  
- **Run**: Experimental runs containing multiple STF files
- **StfFile**: Super Time Frame files with processing status
- **FastMonFile**: Fast monitoring time frame sample files metadata
- **Subscriber**: Message queue subscribers and their configurations
- **PersistentState**: System state persistence for workflow tracking
- **PandaQueue**: PanDA queue configuration for job submission
- **RucioEndpoint**: Rucio data management endpoint definitions

### PCS Models (Physics Configuration System)

Production task configuration for Monte Carlo simulation campaigns:

- **PhysicsCategory**: Physics areas (DVCS, DIS, SIDIS) with digit-based tag numbering
- **PhysicsTag**: Physics process parameter sets (p3001, p3002...) with draft/locked lifecycle
- **EvgenTag**: Event generation configurations (e1, e2...)
- **SimuTag**: Simulation configurations (s1, s2...)
- **RecoTag**: Reconstruction configurations (r1, r2...)
- **BackgroundTag**: Background configurations (k1, k2...)
- **Dataset**: Production datasets composed from locked tags with automatic block management
- **ProdConfig**: Production configuration templates (background mixing, output control, software stack, PanDA/Rucio overrides)
- **Campaign**: Time-ordered grouping of production tasks with a past/current/future lifecycle
- **ProdRequest**: PWG/DSC production request, upstream of ProdTask
- **ProdTask**: Production task composed from a Dataset and ProdConfig with submission command generation

See **[PCS documentation](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/PCS.md)** for full details.

## ActiveMQ Integration

### Automatic Connection Management

The monitor includes built-in ActiveMQ integration that starts automatically when Django launches. This integration:

- **Automatic Startup**: Connects to ActiveMQ when `python manage.py runserver` starts
- **Smart Initialization**: Only connects during normal operation, not during management commands like `migrate` or `test`
- **Configuration-Driven**: Requires `ACTIVEMQ_HOST` environment variable to be set
- **SSL Support**: Handles SSL certificate configuration for secure connections
- **Graceful Cleanup**: Automatically disconnects when Django shuts down

### Implementation Details

- **Connection Manager**: `ActiveMQConnectionManager` (singleton) in `monitor_app/activemq_connection.py`
- **App Integration**: Initialized via `MonitorAppConfig.ready()` in `monitor_app/apps.py`
- **Message Processing**: Handles agent heartbeats and workflow messages
- **Thread Safety**: Uses threading locks for safe singleton operation

### Configuration

Set these environment variables for ActiveMQ integration:

```bash
export ACTIVEMQ_HOST='your-activemq-host'
export ACTIVEMQ_PORT=61612
export ACTIVEMQ_USER='username'
export ACTIVEMQ_PASSWORD='password'
export ACTIVEMQ_USE_SSL=True
export ACTIVEMQ_SSL_CA_CERTS='/path/to/ca-cert.pem'
```

No separate management command is needed - the integration is fully automatic.

## Authentication

### Token-Based Authentication

For programmatic access, the API uses token-based authentication for write operations.

#### Generate a Token

A person gets their own token on the Account tab of their account page
(`/account/?tab=account`, on either face): Show, Create, Regenerate and
Revoke. Only an account that may act on the production system is issued
one (AUTHORITY.md, Tokens). The same actions are an API call:

```bash
# GET: whether you have one; ?show=1 returns the key
# POST {"action": "create" | "regenerate" | "revoke"}
curl -H "Authorization: Token $TOKEN" https://epic-devcloud.org/prod/pcs/api/my-token/
```

Service accounts are issued tokens on the monitor host:

```bash
# Get token for existing user
python manage.py get_token <username>

# Create new user and token
python manage.py get_token <new_username> --create-user
```

#### Use the Token

Include the token in the `Authorization` header.

### Production HTTPS Access

When connecting to the production monitor at `https://pandasserver02.sdcc.bnl.gov/swf-monitor/`, clients need the SSL certificate chain for verification.

#### SSL Certificate Setup

Set the certificate bundle path before making requests:

```bash
export REQUESTS_CA_BUNDLE=/opt/swf-monitor/current/full-chain.pem
```

**Note**: The certificate bundle is deployed automatically by the production deployment script and contains the InCommon RSA IGTF Server CA chain required for pandasserver02.sdcc.bnl.gov certificate validation.

## REST API Endpoints

### Capcom state
- `GET /api/capcom/state/` - Display-ready SWF state for the tjai Capcom
  page. `states` carries tile-exact entries shaped as tjai's
  `capcom.set_state(source, value, color, url)` expects: `swf-system`
  (the cached infrastructure/operations verdict, excluding user workload
  state) and `swf-panda` (running jobs, running tasks, paused tasks, and
  the success percentage over the trailing 12 hours). State values are
  capped at 50 characters; paused-task identities remain in `detail`. `detail`
  carries the numbers behind them. Open read, polled every few minutes;
  externally reachable through the swf-remote proxy
  (`/prod/api/capcom/state/`). Each section degrades independently,
  contributing an UNAVAILABLE tile and `error_text` on failure.
- `GET /api/capcom/user-state/?username=USERNAME` - Display-ready `swf-user`
  tile combining that user's testbed activity/state and effective-user PanDA
  activity over the trailing 24 hours. The endpoint contract is generic; the
  Capcom collector supplies the configured username. Invalid or missing
  usernames return HTTP 400.
- `GET /api/capcom/notices/?since=ISO8601` - Buffered discrete SWF events
  (campaign-delivery, campaign-assessment, task-operation, and
  catalog-integrity notices)
  created strictly after
  `since`; a naive timestamp is read as UTC, and the default window is the
  trailing 24 hours. Rows return oldest-first so a consumer's next cursor is
  the last row's `created_at`; `more` flags a page-capped response that
  should be drained again immediately. Open read. Malformed `since` returns
  HTTP 400. Rows past a 90-day retention window are pruned at ingest;
  consumers keep their own history.
- `POST /api/capcom/notices/ingest/` - Token-authenticated notice write from
  the production operations agent: `{source, title, severity?, detail?,
  url?, dedup_key?}`. No external feed system is contacted from SWF, and no
  external feed credential is held in SWF; feed consumers drain the read
  endpoint from their own side.

### PanDA task operations

- `POST /api/panda/tasks/{jeditaskid}/operations/` - Authenticated request for
  `{"operation": "pause", "reason": "..."}` or `{"operation": "resume"}`. A
  pause without a reason is refused (HTTP 400): no task is paused without a
  recorded reason (Torre Wenaus, 2026-10-28), which the operation record keeps
  and the production dashboard shows. Creates a durable
  operation record and queues the credentialed work to prod-ops; HTTP 202 means
  queued, not completed. This action is restricted to the internal monitor;
  requests arriving through the swf-remote tunnel receive HTTP 403.
- `POST /api/panda/task-operations/` - Authenticated internal-monitor bulk
  task-operation request with `{"operation":
  "pause|resume|retry_failures|finish", "jedi_task_ids": [...]}`, with
  `"reason"` required for pause, recorded on every task's record. The
  endpoint re-reads current PanDA state and queues only eligible tasks:
  `running` for pause, `paused` for resume,
  `finished`/`failed`/`exhausted`/`aborted` for retry_failures, and active
  states for finish. Finish (the PanDA finish command) stops a task while
  keeping completed output; the task ends `finished` and remains
  retryable — the kill command is deliberately not offered, since it
  strands tasks in `aborted`. The executor refuses to retry an Event Service
  task where that would make events a second time, or where it cannot check
  (`monitor_app/panda/es_retry.py`); the operation then ends `failed` with the
  reason as its diagnostic. An aborted task is retried through PanDA's
  reactivation path (retry with new parameters, processed as incexec —
  the plain retry command refuses aborted); the executor selects the path
  by the task's observed state. A `retry_failures` request may carry
  `"new_parameters": {"ram_count_mb": N, "walltime_hours": H,
  "target_queue": "QUEUE"}` (any of the three): the retry then changes
  the task's memory per core, wall time and target queue, in PanDA form
  `ramCount` with `ramUnit` MBPerCore, `walltime` in seconds and `site`
  (a name from the cached PanDA queue inventory; an unknown name is
  refused with the known names), merged into the task's stored
  parameters through the same reactivation path for every task of the
  batch; the values are recorded on each operation record's evidence. Prod-ops sends
  the accepted scalar PanDA commands one second apart and records each task's
  verified outcome (retry verified when the task leaves its terminal state,
  kill when it reaches `aborting`/`aborted`).
- `GET /api/panda/task-operations/{operation_id}/` - Authenticated durable
  operation state for the task page's bounded SSE backstop. `verified` is the
  only successful terminal state; `unverified` means PanDA accepted the request
  but the expected task-state transition was not observed before the deadline.
- `POST /api/panda/task-operations/{operation_id}/state/` - Token-authenticated
  prod-ops lifecycle callback. This is an internal executor endpoint, not a
  browser action.
- `POST /api/panda/rse-deletions/` - Internal-monitor request, by the
  operations role, to preview removing a dataset pattern from a production
  disk RSE (`{"rse": "BNL-XRD", "pattern": "/RECO/26.03.0/*"}`). Queues the
  prod-ops agent's live preview; removes nothing (swf-epicprod
  `docs/STORAGE.md`, Removing datasets from an RSE).
- `GET /api/panda/rse-deletions/{deletion_id}/` - Authenticated state of one
  request as the agent last wrote it: status, the preview plan, and the
  removal outcomes. 404 until the agent has taken the request.
- `POST /api/panda/rse-deletions/{deletion_id}/execute/` - Internal-monitor
  confirmation by the operations role (`{"confirm_rse": "<RSE>"}`, the RSE
  typed back) of a previewed request less than an hour old. Removes the
  datasets the preview found eligible, each checked again live; immediate
  and irreversible. One removal per RSE runs at a time.

### System Agents
- `GET /api/systemagents/` - List all agents
- `POST /api/systemagents/` - Create new agent
- `GET /api/systemagents/{id}/` - Get specific agent
- `PATCH /api/systemagents/{id}/` - Update agent
- `DELETE /api/systemagents/{id}/` - Delete agent

### Application Logs
- `GET /api/logs/` - List logs with filtering
- `POST /api/logs/` - Create log entry
- `GET /api/logs/summary/` - Get log summary by app/instance

### Runs
- `GET /api/runs/` - List experimental runs
- `POST /api/runs/` - Create new run
- `GET /api/runs/{id}/` - Get specific run
- `PATCH /api/runs/{id}/` - Update run

### STF Files
- `GET /api/stf-files/` - List STF files
- `POST /api/stf-files/` - Register new STF file
- `GET /api/stf-files/{id}/` - Get specific file
- `PATCH /api/stf-files/{id}/` - Update file status

### Subscribers
- `GET /api/subscribers/` - List subscribers
- `POST /api/subscribers/` - Create subscriber
- `PATCH /api/subscribers/{id}/` - Update subscriber

### Fast Monitoring Files
- `GET /api/fastmon-files/` - List fast monitoring files
- `POST /api/fastmon-files/` - Register new fast monitoring file
- `GET /api/fastmon-files/{id}/` - Get specific file
- `PATCH /api/fastmon-files/{id}/` - Update file metadata

### Workflows
- `GET /api/workflows/` - List STF workflows
- `POST /api/workflows/` - Create new workflow
- `GET /api/workflows/{id}/` - Get specific workflow
- `PATCH /api/workflows/{id}/` - Update workflow status

### Workflow Stages
- `GET /api/workflow-stages/` - List agent workflow stages
- `POST /api/workflow-stages/` - Create workflow stage
- `GET /api/workflow-stages/{id}/` - Get specific stage
- `PATCH /api/workflow-stages/{id}/` - Update stage status

### Workflow Messages
- `GET /api/workflow-messages/` - List workflow messages
- `POST /api/workflow-messages/` - Create workflow message
- `GET /api/workflow-messages/{id}/` - Get specific message

### System State
- `GET /api/state/next-run-number/` - Get next available run number

### PCS - Physics Configuration System

All PCS endpoints are under `/pcs/api/`. See **[PCS documentation](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/PCS.md)** for full API reference with examples.

- `GET/POST /pcs/api/physics-categories/` - List/create physics categories
- `GET/POST /pcs/api/physics-tags/` - List/create physics tags (number auto-assigned)
- `GET/PATCH /pcs/api/physics-tags/{N}/` - Get/update physics tag (draft only)
- `POST /pcs/api/physics-tags/{N}/lock/` - Lock physics tag (one-way)
- `GET/POST /pcs/api/evgen-tags/` - List/create evgen tags
- `GET/POST /pcs/api/simu-tags/` - List/create simu tags
- `GET/POST /pcs/api/reco-tags/` - List/create reco tags
- `GET/POST /pcs/api/background-tags/` - List/create background tags
- `GET/POST /pcs/api/datasets/` - List/create datasets (all tags must be locked)
- `POST /pcs/api/datasets/{id}/add-block/` - Add next block to dataset
- `GET/POST /pcs/api/prod-configs/` - List/create production configs
- `GET/PATCH/DELETE /pcs/api/prod-configs/{id}/` - Get/update/delete production config
- `GET/POST /pcs/api/prod-tasks/` - List/create production tasks
- `GET/PATCH/DELETE /pcs/api/prod-tasks/{id}/` - Get/update/delete production task

### PanDA Production Monitoring

Read-only JSON endpoints under `/swf-monitor/api/panda/` for external consumers (alarm engines, cron tools, dashboards) that need structured PanDA data without the MCP session/streaming protocol overhead. Response shape matches the `panda_*` MCP tools for consistency.

- `GET /api/panda/tasks/` - List JEDI tasks with per-task job counts and cursor pagination
  - Query params: `days` (default 7), `status`, `username` (supports `%`), `taskname` (supports `%`), `reqid`, `workinggroup`, `processingtype` (supports `%`), `limit` (default 50, max 200), `before_id` (cursor)
  - Response: `{items, total_count, has_more, next_before_id, summary, filters}`
  - Each task includes native JEDI fields (`failurerate`, `progress`, `status`, `taskname`, `username`, `workinggroup`, …) plus aggregated job counts:
    - `nactive` — jobs in non-terminal states (`running`, `activated`, `starting`, `holding`, `transferring`, `merging`, etc.)
    - `nfinished` — jobs with `jobstatus = 'finished'`
    - `nfailed` — jobs with `jobstatus = 'failed'`
    - Cancelled and closed jobs are excluded by design — alarms surface what operators don't know; they know when they cancel
- `GET /api/panda/tasks/<jeditaskid>/` - Single task detail (same per-task schema as above)
- `GET /api/panda/activity/` - Aggregate counts by task status and job status
  - Query params: `days` (default 1), `username`, `site`, `workinggroup`
- `GET /api/panda/seconds-per-event/` - The measured cost of an event of one production configuration on one queue: the median of wall over the payload's own event count across the configuration's finished production jobs on the queue. Sizes the node harness's unit (swf-epicprod NODE_EVENT_DISPATCHER.md; the submitter's `--es-quantum-s`).
  - Query params: `task` (the task name, matched as a prefix), `queue`, `days` (default 14)
  - Response: `{task, queue, days, jobs, median_wall_s, median_events, s_per_event}`; `jobs` 0 and `s_per_event` null without a measurement
- `GET /panda/queues/census/json/` - The per-queue job census (`monitor_app/panda/census.py`): the pressure input of the production dispatcher (swf-epicprod CONTINUOUS_PRODUCTION.md, The dispatcher) and the ready-queue page's source. No authentication; plain JSON.
  - Query params: `refresh=1` rebuilds the hourly calibration.
  - Response: `{observed_at, calibration_built_at, calibration_days, queues: {<queue>: {...}}}`. Per queue: `by_status` (jobs, cores and the production subset per `jobsactive4` status), `not_started` (defined, waiting, assigned, activated, sent, starting), `not_started_production`, `running`, `finishing` (holding, transferring, merging), `tasks_active` (production tasks pinned to the queue that have not ended), `calibration` (median and p90 finished walltime and p90 start latency in hours of production jobs, and their count, over 14 days; `peak_running`, the peak concurrent running jobs of any type over 14 days), `ceiling` (the peak or the current running count, whichever is higher), `hours_at_capacity` (not started × median walltime ÷ ceiling; null without a calibration), and `gate` over the last six hours (`finished`, `failed`, `fast_failed` for failures under a quarter of the median walltime, `useful_rate_per_h`).

Authentication: `TunnelAuthentication` (X-Remote-User via swf-remote proxy) + `SessionAuthentication` + `TokenAuthentication`. A localhost request without X-Remote-User carries no tunnel identity and falls through to session or token authentication; swf-remote's own service calls name their identity explicitly. Writes by a person are subject to the authority gate ([AUTHORITY.md](AUTHORITY.md)).

## Server-Sent Events (SSE) Streaming

### Overview
The monitor provides real-time message streaming via Server-Sent Events by forwarding ActiveMQ messages to receivers via HTTPS REST. This allows receivers to be geographically distributed anywhere with internet access, without requiring distributed ActiveMQ infrastructure - only HTTPS connectivity is needed.

### Endpoints

#### Stream Messages
- **URL**: `GET /api/messages/stream/`
- **Authentication**: Token required
- **Protocol**: HTTPS (port 443)
- **Content-Type**: `text/event-stream`

#### Query Parameters
- `msg_types`: Comma-separated message types to filter (e.g., `stf_gen,data_ready`)
- `agents`: Comma-separated agent names to filter (e.g., `daq-simulator,data-agent`)
- `run_ids`: Comma-separated run IDs to filter (e.g., `run-001,run-002`)

#### Example Usage
```bash
curl -H "Authorization: Token YOUR_TOKEN" \
     "https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/messages/stream/?msg_types=stf_gen,data_ready&agents=daq-simulator"
```

#### Stream Status
- **URL**: `GET /api/messages/stream/status/`
- **Authentication**: Token required
- **Returns**: Current broadcaster status and connected client count

```json
{
    "connected_clients": 2,
    "client_ids": ["uuid1", "uuid2"],
    "client_filters": {...}
}
```

### Message Format
SSE events use the following format:
```
event: message_type
data: {"msg_type": "stf_gen", "processed_by": "daq-simulator", "run_id": "run-001", ...}

event: heartbeat
data: {"timestamp": 1640995200.0}

event: connected
data: {"client_id": "uuid", "status": "connected"}
```

### Architecture
- **Message Routing**: ActiveMQ messages are relayed to SSE clients via Redis channel layer
- **Client Management**: Each client gets a dedicated message queue with configurable filtering
- **Scalability**: Redis-backed channel layer supports multiple Django processes
- **Reliability**: Automatic client cleanup and connection management

## Model Context Protocol (MCP)

The MCP server is a standalone FastMCP service, documented in **[MCP.md](MCP.md)**.

## Agent Integration

### REST Logging

Agents can send logs using the `swf-common-lib` package:

```python
import logging
from swf_common_lib.rest_logging import setup_rest_logging

# Setup - the infrastructure handles URLs automatically
logger = setup_rest_logging(
    app_name='my_agent',
    instance_name='agent_001'
)

# Use standard Python logging
logger.info("Agent started")
logger.error("Processing failed")
```

### Logging Endpoint

- **URL**: `/api/logs/`
- **Method**: POST
- **Authentication**: None required
- **Content-Type**: `application/json`

Example log entry:
```json
{
    "app_name": "data_agent",
    "instance_name": "agent_001", 
    "timestamp": "2025-01-15T10:30:00.000Z",
    "level": 20,
    "levelname": "INFO",
    "message": "Processing file batch 1/10",
    "module": "data_processor",
    "funcname": "process_batch",
    "lineno": 45,
    "process": 1234,
    "thread": 5678
}
```

## Management Commands

- `createsuperuser` - Create admin user
- `get_token <username> [--create-user]` - Generate API token

## Error Handling

### HTTP Status Codes
- `200` - Success
- `201` - Created
- `400` - Bad Request
- `401` - Unauthorized
- `403` - Forbidden
- `404` - Not Found
- `500` - Internal Server Error

For detailed API schemas and examples, see the interactive documentation at `https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/schema/swagger-ui/`.
