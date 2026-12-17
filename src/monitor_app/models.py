import functools
import logging
import os
import time
import uuid
from datetime import timedelta
from django.db import models
from django.utils import timezone


@functools.lru_cache(maxsize=1)
def _boot_time():
    """This host's boot time, epoch seconds (/proc/stat btime); None if unreadable."""
    try:
        with open('/proc/stat') as f:
            return next(int(line.split()[1]) for line in f if line.startswith('btime '))
    except (OSError, StopIteration, ValueError):
        return None


def _agent_process_gone(pid, last_heartbeat):
    """True when no process on this host is the agent that sent last_heartbeat.

    The pid is gone from /proc, or it now names a process started after that
    heartbeat: the agent's own process sent it, so a later start means the
    pid was reused. An unreadable process counts as present; the heartbeat
    age remains the backstop.
    """
    try:
        with open(f'/proc/{pid}/stat') as f:
            stat = f.read()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    btime = _boot_time()
    if btime is None:
        return False
    try:
        # Field 22, starttime in clock ticks since boot; the fields after the
        # command name's closing parenthesis start at field 3.
        ticks = int(stat[stat.rindex(')') + 2:].split()[19])
    except (ValueError, IndexError):
        return False
    started = btime + ticks / os.sysconf('SC_CLK_TCK')
    return started > last_heartbeat.timestamp() + 1


VALID_KINDS = (
    'alarm',
    'event',
    'engine_run',
    'team',
    'memory',
    'list',
    'action',
)

VALID_STATUSES = ('active', 'done', 'blocked', 'failed')


def _new_entry_id() -> str:
    """UUID4 default for Entry.id. Module-level so migrations can serialize it."""
    return str(uuid.uuid4())


class EntryContext(models.Model):
    """Project/topic grouping for generic entries."""
    name = models.CharField(max_length=255, primary_key=True)
    title = models.CharField(max_length=255, blank=True, default='')
    description = models.TextField(blank=True, default='')
    timestamp_created = models.FloatField(default=time.time)
    timestamp_modified = models.FloatField(default=time.time)
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = 'entry_context'

    def __str__(self):
        return self.name


class Entry(models.Model):
    """Generic document-store row used by alarm configs, events, and runs."""

    id = models.CharField(max_length=36, primary_key=True,
                          default=_new_entry_id)
    title = models.CharField(max_length=255, blank=True, default='')
    content = models.TextField(blank=True, default='')
    kind = models.CharField(max_length=50)
    context = models.ForeignKey(EntryContext, on_delete=models.PROTECT,
                                null=True, blank=True, related_name='entries')
    name = models.CharField(max_length=255, null=True, blank=True)
    data = models.JSONField(null=True, blank=True)
    priority = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=50, null=True, blank=True)
    archived = models.BooleanField(default=False)
    parent = models.ForeignKey('self', on_delete=models.SET_NULL,
                               null=True, blank=True, related_name='children')
    timestamp_created = models.FloatField(default=time.time)
    timestamp_modified = models.FloatField(default=time.time)
    deleted_at = models.FloatField(null=True, blank=True)

    class Meta:
        db_table = 'entry'
        constraints = [
            models.UniqueConstraint(
                fields=['context', 'name'],
                condition=models.Q(name__isnull=False),
                name='uniq_context_name',
            ),
        ]
        indexes = [
            models.Index(fields=['kind', 'timestamp_created']),
            models.Index(fields=['context', 'kind', 'timestamp_created']),
            models.Index(fields=['archived']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        slug = (self.data or {}).get('entry_id') or self.name or self.id[:8]
        return f'{self.kind}:{slug}'

    @property
    def entry_id(self) -> str | None:
        return (self.data or {}).get('entry_id')


class EntryVersion(models.Model):
    """Immutable snapshot of an Entry before substantive edits."""
    entry = models.ForeignKey(Entry, on_delete=models.CASCADE,
                              related_name='versions')
    version_num = models.IntegerField()
    title = models.CharField(max_length=255, blank=True, default='')
    content = models.TextField(blank=True, default='')
    data = models.JSONField(null=True, blank=True)
    changed_by = models.CharField(max_length=100, default='unknown')
    timestamp = models.FloatField(default=time.time)

    class Meta:
        db_table = 'entry_version'
        constraints = [
            models.UniqueConstraint(fields=['entry', 'version_num'],
                                    name='uniq_entry_version_num'),
        ]
        indexes = [models.Index(fields=['entry', 'timestamp'])]


class SystemAgent(models.Model):
    STATUS_CHOICES = [
        ('UNKNOWN', 'Unknown'),
        ('OK', 'OK'),
        ('WARNING', 'Warning'),
        ('ERROR', 'Error'),
        ('EXITED', 'Exited'),
    ]

    OPERATIONAL_STATE_CHOICES = [
        ('STARTING', 'Starting'),
        ('READY', 'Ready'),
        ('PROCESSING', 'Processing'),
        ('EXITED', 'Exited'),
    ]

    AGENT_TYPE_CHOICES = [
        ('daqsim', 'DAQ Simulator'),
        ('data', 'Data Agent'),
        ('processing', 'Processing Agent'),
        ('fastmon', 'Fast Monitoring Agent'),
        ('workflow_runner', 'Workflow Runner'),
        ('monitor', 'Monitor System'),
        ('sse_sender', 'SSE Test Sender'),
        ('sse_receiver', 'SSE Client/Receiver'),
        ('test', 'Test Agent'),
        ('other', 'Other'),
    ]

    instance_name = models.CharField(max_length=100, unique=True)
    agent_type = models.CharField(max_length=20, choices=AGENT_TYPE_CHOICES)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='UNKNOWN',
    )
    last_heartbeat = models.DateTimeField(null=True, blank=True)
    agent_url = models.URLField(max_length=200, blank=True, null=True)
    
    # Workflow-specific fields
    workflow_enabled = models.BooleanField(default=True)
    current_stf_count = models.IntegerField(default=0)
    total_stf_processed = models.IntegerField(default=0)
    last_stf_processed = models.DateTimeField(null=True, blank=True)

    # Process identification for agent management
    pid = models.IntegerField(null=True, blank=True,
                              help_text="Process ID for kill operations")
    hostname = models.CharField(max_length=100, null=True, blank=True,
                                help_text="Host where agent is running")
    operational_state = models.CharField(
        max_length=20,
        choices=OPERATIONAL_STATE_CHOICES,
        default='STARTING',
        help_text="What the agent is doing (STARTING/READY/PROCESSING/EXITED)"
    )

    # Namespace - identifies the testbed instance this agent belongs to
    namespace = models.CharField(max_length=100, null=True, blank=True, db_index=True,
                                 help_text="Testbed namespace for workflow delineation")

    # Extensible metadata
    metadata = models.JSONField(null=True, blank=True,
                                help_text="Extensible metadata for agent configuration and state")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_systemagent'

    def __str__(self):
        return self.instance_name
        
    def is_workflow_agent(self):
        """Check if this agent participates in STF workflow."""
        return self.agent_type in ['daqsim', 'data', 'processing', 'fastmon']
        
    @classmethod
    def mark_stale_agents(cls):
        """Mark agents EXITED that have gone without reporting it.

        An agent is gone when its heartbeat is 3+ minutes old, or, for an
        agent on this host, as soon as its recorded process no longer
        exists. The second catches an agent killed before it could report
        EXITED (supervisord's SIGKILL, a crash, the OOM killer) on the next
        read, rather than three minutes later.
        """
        log = logging.getLogger(__name__)
        threshold = timezone.now() - timedelta(minutes=3)
        live = cls.objects.exclude(status='EXITED').exclude(operational_state='EXITED')
        count = live.filter(last_heartbeat__lt=threshold).update(
            status='EXITED', operational_state='EXITED')
        if count:
            log.info(f"Marked {count} stale agent(s) as EXITED")

        import socket
        here = socket.gethostname()
        gone = [a for a in live.filter(hostname=here, pid__isnull=False,
                                       last_heartbeat__isnull=False)
                .only('pk', 'pid', 'last_heartbeat')
                if _agent_process_gone(a.pid, a.last_heartbeat)]
        if gone:
            # Only the row as inspected: a restarted agent heartbeats into
            # the same row with a new PID, and is not the process found gone.
            n = sum(cls.objects.filter(pk=a.pk, pid=a.pid,
                                       last_heartbeat=a.last_heartbeat)
                    .exclude(status='EXITED')
                    .update(status='EXITED', operational_state='EXITED')
                    for a in gone)
            if n:
                log.info(f"Marked {n} agent(s) EXITED: process gone")
            count += n
        return count

    def update_stf_stats(self, increment_current=0, increment_total=0):
        """Update STF processing statistics."""
        self.current_stf_count += increment_current
        self.total_stf_processed += increment_total
        if increment_total > 0:
            self.last_stf_processed = timezone.now()
        self.save()

class AppLog(models.Model):
    LEVEL_CHOICES = [
        (logging.CRITICAL, 'CRITICAL'),
        (logging.ERROR, 'ERROR'),
        (logging.WARNING, 'WARNING'),
        (logging.INFO, 'INFO'),
        (logging.DEBUG, 'DEBUG'),
        (logging.NOTSET, 'NOTSET'),
    ]
    app_name = models.CharField(max_length=100, db_index=True)
    instance_name = models.CharField(max_length=100, db_index=True)
    timestamp = models.DateTimeField(db_index=True)
    level = models.IntegerField(choices=LEVEL_CHOICES, default=logging.NOTSET, db_index=True)
    levelname = models.CharField(max_length=50)
    message = models.TextField()
    module = models.CharField(max_length=255)
    funcname = models.CharField(max_length=255)
    lineno = models.IntegerField()
    process = models.IntegerField()
    thread = models.BigIntegerField()
    extra_data = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = 'swf_applog'
        ordering = ['-timestamp']
        verbose_name_plural = "App Logs"
        indexes = [
            models.Index(fields=['timestamp', 'app_name', 'instance_name']),
        ]

    def __str__(self):
        return f'{self.timestamp} - {self.app_name}:{self.instance_name} - {self.get_level_display()} - {self.message}'

    def save(self, *args, **kwargs):
        # An action record's importance and live default are set by their
        # meaning at the write, whoever writes it: the web tier, the MCP
        # tools, the ops agent's REST posts (ACTION_STREAM.md, Importance).
        if (self._state.adding and self.app_name == 'epicprod'
                and isinstance(self.extra_data, dict) and self.extra_data.get('action')):
            from .epicprod_logging import publication
            publication(self.extra_data, self.levelname)
        super().save(*args, **kwargs)

"""
Django models for the SWF Fast Monitoring Agent database.

This module defines the core data models for tracking Super Time Frame (STF) files, message queue subscribers, 
and dispatch operations in the ePIC streaming workflow testbed.
"""

class FileStatus(models.TextChoices):
    """
    Status choices for STF file processing lifecycle.
    Tracks the processing state of Super Time Frame files from initial registration through final message queue dispatch.
    
    Registered: file added to the DB 
    Processing: Any pre-treatment before dispatching to MQ
    Processed: Pre-treatment complete, ready to dispatch 
    Done: sent to MQ
    Failed: Some problem in the workflow
    """
    REGISTERED = "registered", "Registered"
    PROCESSING = "processing", "Processing"
    PROCESSED = "processed", "Processed"
    FAILED = "failed", "Failed"
    DONE = "done", "Done"


class Run(models.Model):
    """
    Represents a data-taking run in the ePIC detector system.
    
    Attributes:
        run_id: Auto-incrementing primary key
        run_number: Unique identifier for the run, defined by DAQ 
        start_time: When the run began
        end_time: When the run ended (null if still active)
        run_conditions: JSON field storing experimental conditions
    """
    run_id = models.AutoField(primary_key=True)
    run_number = models.IntegerField(unique=True)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True, blank=True)
    run_conditions = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = 'swf_runs'

    def __str__(self):
        return f"Run {self.run_number}"


class StfFile(models.Model):
    """
    Represents a Super Time Frame (STF) file in the data acquisition system.
    Each file is tracked with metadata, processing status, and location
    information for monitoring and message queue dispatch.
    
    Attributes:
        file_id: UUID primary key for unique file identification
        run: Foreign key to the associated Run
        machine_state: Detector state during data collection (e.g., "physics", "cosmics")
        file_url: URL location of the STF file, intended for remote access
        file_size_bytes: Size of the file in bytes
        checksum: File integrity checksum
        created_at: Timestamp when file record was created
        status: Current processing status (FileStatus enum)
        metadata: JSON field for additional file metadata
    """
    file_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name='stf_files')
    machine_state = models.CharField(max_length=64, default="physics")
    stf_filename = models.CharField(max_length=255, unique=True)
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    checksum = models.CharField(max_length=64, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=20,
        choices=FileStatus.choices,
        default=FileStatus.REGISTERED
    )
    metadata = models.JSONField(null=True, blank=True)
    
    # Workflow integration fields
    workflow_id = models.UUIDField(null=True, blank=True, db_index=True)
    daq_state = models.CharField(max_length=20, null=True, blank=True)
    daq_substate = models.CharField(max_length=20, null=True, blank=True)
    workflow_status = models.CharField(max_length=30, null=True, blank=True)
    # Number of TF (time frames) contained within this STF file
    tf_count = models.IntegerField(null=True, blank=True)

    class Meta:
        db_table = 'swf_stf_files'

    def __str__(self):
        return f"STF File {self.file_id}"


class Subscriber(models.Model):
    """
    Represents a message queue subscriber in the monitoring system. 
    Subscribers receive notifications about STF files via ActiveMQ directly or SSE.
    
    Attributes:
        subscriber_id: Auto-incrementing primary key
        subscriber_name: Unique name identifying the subscriber
        fraction: Fraction of messages to receive  
        description: Human-readable description of the subscriber
        is_active: Whether the subscriber is currently active
        created_at: Timestamp when record was created
        updated_at: Timestamp when record was last updated
        delivery_type: How messages are delivered (activemq or sse)
        client_ip: IP address for SSE subscribers
        client_location: Geographic location for SSE subscribers
        connected_at: When SSE subscriber connected
        disconnected_at: When SSE subscriber disconnected
        last_activity: Last activity timestamp for SSE subscribers
        message_filters: JSON filters for SSE message selection
        messages_received: Count of messages received
        messages_sent: Count of messages sent (SSE)
        messages_dropped: Count of messages dropped due to queue overflow (SSE)
    """
    DELIVERY_TYPE_CHOICES = [
        ('activemq', 'ActiveMQ Direct'),
        ('sse', 'Server-Sent Events'),
    ]
    
    subscriber_id = models.AutoField(primary_key=True)
    subscriber_name = models.CharField(max_length=255, unique=True)
    fraction = models.FloatField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    # New fields for SSE support
    delivery_type = models.CharField(
        max_length=20, 
        choices=DELIVERY_TYPE_CHOICES, 
        default='activemq'
    )
    
    # SSE-specific connection info (null for ActiveMQ subscribers)
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    client_location = models.CharField(max_length=255, blank=True, default='')
    connected_at = models.DateTimeField(null=True, blank=True)
    disconnected_at = models.DateTimeField(null=True, blank=True)
    last_activity = models.DateTimeField(null=True, blank=True)
    
    # Message filters (for SSE subscribers)
    # Format: {"msg_types": ["stf_gen"], "agents": ["daq-simulator"], "run_ids": [1001]}
    message_filters = models.JSONField(default=dict, blank=True)
    
    # Statistics (applicable to both types)
    messages_received = models.IntegerField(default=0)
    messages_sent = models.IntegerField(default=0)  # For SSE
    messages_dropped = models.IntegerField(default=0)  # For SSE queue overflow

    class Meta:
        db_table = 'swf_subscribers'
        indexes = [
            models.Index(fields=['delivery_type', 'is_active']),
        ]

    def __str__(self):
        return self.subscriber_name



class FastMonFile(models.Model):
    """
    Represents a Time Frame (TF) file for fast monitoring.
    TF files are subsamples of Super Time Frame (STF) files, processed for rapid monitoring.

    Attributes:
        tf_file_id: UUID primary key for unique TF file identification
        stf_file: Foreign key to the parent STF file this TF is derived from
        tf_filename: Unique filename for the TF file
        file_size_bytes: Size of the TF file in bytes
        checksum: File integrity checksum
        status: Current processing status (FileStatus enum)
        metadata: JSON field for flexible storage of TF-specific metadata
        created_at: Timestamp when TF record was created
        updated_at: Timestamp when TF record was last modified
    """
    tf_file_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stf_file = models.ForeignKey(StfFile, on_delete=models.CASCADE, related_name='tf_files')
    tf_filename = models.CharField(max_length=255, unique=True)
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    checksum = models.CharField(max_length=64, null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=FileStatus.choices,
        default=FileStatus.REGISTERED
    )
    metadata = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # TF-level summary fields (filled when TFs are generated from the STF)
    tf_count = models.IntegerField(null=True, blank=True)
    tf_first = models.IntegerField(null=True, blank=True)
    tf_last = models.IntegerField(null=True, blank=True)

    class Meta:
        db_table = 'swf_fastmon_files'

    def __str__(self):
        return f"TF File {self.tf_filename}"


class TFSlice(models.Model):
    """
    Represents a Time Frame slice for fast processing workflow.
    Each TF slice is a small portion (~15 per STF sample) that can be
    processed independently by workers in ~30 seconds.
    """
    id = models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')
    fastmon_file = models.ForeignKey(FastMonFile, on_delete=models.CASCADE, related_name='tf_slices')
    slice_id = models.IntegerField()  # Serial number within STF sample (1-15)
    tf_first = models.IntegerField()  # First TF in the range
    tf_last = models.IntegerField()   # Last TF in the range
    tf_count = models.IntegerField()  # Number of TFs in the slice
    run_number = models.IntegerField(db_index=True)
    status = models.CharField(max_length=20, default='queued')
    retries = models.IntegerField(default=0)
    metadata = models.JSONField(null=True, blank=True)
    result = models.JSONField(null=True, blank=True)
    error = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Processing tracking
    assigned_worker = models.CharField(max_length=255, null=True, blank=True)
    assigned_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'swf_tf_slices'
        indexes = [
            models.Index(fields=['run_number', 'status']),
            models.Index(fields=['fastmon_file', 'status'], name='swf_tf_slic_fastmon_status_idx'),
            models.Index(fields=['status', 'created_at']),
        ]
        unique_together = [['fastmon_file', 'slice_id']]

    def __str__(self):
        return f"Slice {self.slice_id} of {self.fastmon_file.tf_filename}"


class Worker(models.Model):
    """
    Tracks workers processing TF slices in the fast processing workflow.
    Records both active and inactive workers for historical analysis.
    """
    worker_id = models.CharField(max_length=255, primary_key=True)
    run_number = models.IntegerField(db_index=True)
    panda_job = models.CharField(max_length=255)
    location = models.CharField(max_length=255)  # batch queue
    status = models.CharField(max_length=20)
    current_slice_id = models.IntegerField(null=True, blank=True)
    tf_filename = models.CharField(max_length=255, null=True, blank=True)
    slices_completed = models.IntegerField(default=0)
    last_heartbeat = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = 'swf_workers'
        indexes = [
            models.Index(fields=['run_number', 'status']),
        ]

    def __str__(self):
        return f"Worker {self.worker_id}"


class RunState(models.Model):
    """
    Tracks the current processing state for each run in the fast processing workflow.
    Provides quick access to run-level statistics and status.
    """
    run_number = models.IntegerField(primary_key=True)
    phase = models.CharField(max_length=20)
    state = models.CharField(max_length=20)
    substate = models.CharField(max_length=20, null=True, blank=True)
    target_worker_count = models.IntegerField()
    active_worker_count = models.IntegerField(default=0)
    stf_samples_received = models.IntegerField(default=0)
    slices_created = models.IntegerField(default=0)
    slices_queued = models.IntegerField(default=0)
    slices_processing = models.IntegerField(default=0)
    slices_completed = models.IntegerField(default=0)
    slices_failed = models.IntegerField(default=0)
    state_changed_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    metadata = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = 'swf_run_state'

    def __str__(self):
        return f"Run {self.run_number} - {self.state}/{self.phase}"


class SystemStateEvent(models.Model):
    """
    Event log for time-travel replay of system state.
    Records all significant events in the fast processing workflow.
    """
    event_id = models.AutoField(primary_key=True)
    timestamp = models.DateTimeField(db_index=True)
    run_number = models.IntegerField(db_index=True)
    event_type = models.CharField(max_length=50, db_index=True)
    state = models.CharField(max_length=20, db_index=True)
    substate = models.CharField(max_length=20, null=True, blank=True, db_index=True)
    event_data = models.JSONField()

    class Meta:
        db_table = 'swf_system_state_events'
        indexes = [
            models.Index(fields=['timestamp', 'run_number']),
        ]

    def __str__(self):
        return f"Event {self.event_id} - {self.event_type} at {self.timestamp}"


EXTERNAL_FACE_DEFAULT = 'https://epic-devcloud.org'


def external_face_base_url():
    """Base URL of the system's external web face (the swf-remote host).

    The single code location where the external name is specified; the
    runtime value is the SysConfig key 'external_face_base_url'. Emitted
    external links, the external status probes, and the corun-ai URL
    defaults all derive from here.
    """
    base = SysConfig.get_setting('external_face_base_url',
                                 EXTERNAL_FACE_DEFAULT)
    return str(base or EXTERNAL_FACE_DEFAULT).rstrip('/')


class SysConfig(models.Model):
    """
    Human-set system configuration as one JSON document.

    Distinct from PersistentState, which is machine-maintained state
    (counters, run numbers): SysConfig holds operator-adjustable knobs —
    live-stream policy, sweep cadences, report settings — viewable and
    editable on the System page. All system configuration lives here, in
    the database, adjustable through the UI without deploys.
    """
    id = models.AutoField(primary_key=True)  # single record, id=1
    config_data = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=100, blank=True, default='')

    class Meta:
        db_table = 'swf_sys_config'

    @classmethod
    def get_config(cls):
        """Get the complete configuration JSON object."""
        obj, _ = cls.objects.get_or_create(id=1, defaults={'config_data': {}})
        return obj.config_data

    @classmethod
    def get_setting(cls, key, default=None):
        """Read one setting; a missing key is seeded with the default.

        SysConfig sets things: a knob in use may never hide behind a code
        default. The first read of an unset key writes the default into the
        document — visible on the System page, recorded in the action
        stream — and returns it.
        """
        config = cls.get_config()
        if key in config:
            return config[key]
        cls.update_config({key: default}, username='autoseed')
        from .epicprod_logging import log_epicprod_action
        # Mechanical seeding, not an operator decision: recorded, never
        # on the live feed (operator edits via update_config stay live).
        # The catalog's autoseed flag sets it low and not live; a call
        # site's own values do not override the catalog.
        log_epicprod_action(
            'web', 'sysconfig_edit', username='autoseed', autoseed=True,
            sublevel='low', live_default=False,
            summary=f'seeded {key} at its code default {default!r}',
            message=f'sysconfig_edit ok — autoseeded {key}={default!r} '
                    f'(first read of unset key)')
        return default

    @classmethod
    def update_config(cls, updates, username=''):
        """Merge updates into the configuration (top-level key merge)."""
        from django.db import transaction
        with transaction.atomic():
            obj, _ = cls.objects.select_for_update().get_or_create(
                id=1, defaults={'config_data': {}})
            obj.config_data.update(updates)
            if username:
                obj.updated_by = username
            obj.save()
            return obj.config_data

    @classmethod
    def replace_config(cls, config, username=''):
        """Replace the whole configuration document (System page editor)."""
        from django.db import transaction
        if not isinstance(config, dict):
            raise ValueError('SysConfig document must be a JSON object')
        with transaction.atomic():
            obj, _ = cls.objects.select_for_update().get_or_create(
                id=1, defaults={'config_data': {}})
            obj.config_data = config
            if username:
                obj.updated_by = username
            obj.save()
            return obj.config_data


class PersistentState(models.Model):
    """
    Persistent state store with stable schema - just stores JSON.
    Never modify this schema - it must remain stable across all deployments.

    Single record stores all persistent state as JSON blob.
    Use get_state() and update_state() methods to access nested data.
    """
    id = models.AutoField(primary_key=True)  # Always have ID=1
    state_data = models.JSONField(default=dict)  # All state stored here
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'swf_persistent_state'
        
    @classmethod
    def get_state(cls):
        """Get the complete state JSON object."""
        obj, created = cls.objects.get_or_create(id=1, defaults={'state_data': {}})
        return obj.state_data
    
    @classmethod
    def update_state(cls, updates):
        """Update state with new values (dict merge)."""
        from django.db import transaction
        with transaction.atomic():
            obj, created = cls.objects.select_for_update().get_or_create(
                id=1, 
                defaults={'state_data': {}}
            )
            obj.state_data.update(updates)
            obj.save()
            return obj.state_data
    
    @classmethod
    def next_number(cls, name, start=1):
        """The next number of the counter ``name``, atomically: it only
        rises, so no number is given twice. Kept as ``next_<name>``; a new
        counter begins at ``start``."""
        from django.db import transaction
        with transaction.atomic():
            obj, created = cls.objects.select_for_update().get_or_create(
                id=1, defaults={'state_data': {}})
            key = f'next_{name}'
            current = int(obj.state_data.get(key) or start)
            obj.state_data[key] = current + 1
            obj.save()
            return current

    @classmethod
    def get_next_run_number(cls):
        """Get next run number atomically and update last run info."""
        from django.db import transaction
        from django.utils import timezone
        
        with transaction.atomic():
            obj, created = cls.objects.select_for_update().get_or_create(
                id=1,
                defaults={'state_data': {
                    'next_run_number': 100010,  # Start higher to avoid test data conflicts
                    'last_run_number': None,
                    'last_run_start_time': None
                }}
            )
            
            # Initialize if missing
            if 'next_run_number' not in obj.state_data:
                obj.state_data['next_run_number'] = 100010  # Start higher to avoid test data conflicts
            
            current_run = obj.state_data['next_run_number']
            current_time = timezone.now().isoformat()
            
            # Update state for this run
            obj.state_data.update({
                'next_run_number': current_run + 1,
                'last_run_number': current_run,
                'last_run_start_time': current_time
            })
            obj.save()
            
            return current_run

    @classmethod
    def get_next_agent_id(cls):
        """Get next agent ID atomically and update last agent info."""
        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            obj, created = cls.objects.select_for_update().get_or_create(
                id=1,
                defaults={'state_data': {
                    'next_agent_id': 1,  # Start at 1
                    'last_agent_id': None,
                    'last_agent_registration_time': None
                }}
            )

            # Initialize if missing
            if 'next_agent_id' not in obj.state_data:
                obj.state_data['next_agent_id'] = 1  # Start at 1

            current_agent_id = obj.state_data['next_agent_id']
            current_time = timezone.now().isoformat()

            # Update state for this agent
            obj.state_data.update({
                'next_agent_id': current_agent_id + 1,
                'last_agent_id': current_agent_id,
                'last_agent_registration_time': current_time
            })
            obj.save()

            return current_agent_id

    @classmethod
    def get_next_workflow_execution_id(cls):
        """Get next workflow execution sequence number atomically."""
        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            obj, created = cls.objects.select_for_update().get_or_create(
                id=1,
                defaults={'state_data': {
                    'next_workflow_execution_id': 1,
                    'last_workflow_execution_id': None,
                    'last_workflow_execution_time': None
                }}
            )

            current_time = timezone.now().isoformat()
            current_id = obj.state_data.get('next_workflow_execution_id', 1)

            obj.state_data.update({
                'next_workflow_execution_id': current_id + 1,
                'last_workflow_execution_id': current_id,
                'last_workflow_execution_time': current_time
            })
            obj.save()

            return current_id


class UserPreference(models.Model):
    """Per-user UI and workflow preferences stored as a JSON object."""
    username = models.CharField(max_length=150, unique=True)
    prefs = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'user_preference'
        ordering = ['username']

    def __str__(self):
        return self.username

    @classmethod
    def get_prefs(cls, username):
        if not username:
            return {}
        row = cls.objects.filter(username=username).first()
        return dict(row.prefs or {}) if row else {}

    @classmethod
    def set_pref(cls, username, key, value):
        """Set one top-level preference key.

        Reserved keys are refused loudly: ``authority`` decides who may act
        on the system (authority.py) and is writable only through
        ``authority.set_authority``, so no general preferences surface can
        become a path to privilege.
        """
        from .authority import AUTHORITY_KEY
        if key == AUTHORITY_KEY:
            raise ValueError(
                f"'{key}' is reserved; write it through "
                'monitor_app.authority.set_authority')
        if not username or not key:
            return None
        from django.db import transaction
        with transaction.atomic():
            row, _ = cls.objects.select_for_update().get_or_create(
                username=username,
                defaults={'prefs': {}},
            )
            prefs = dict(row.prefs or {})
            prefs[key] = value
            row.prefs = prefs
            row.save(update_fields=['prefs', 'updated_at'])
            return row


class PandaQueue(models.Model):
    """
    Represents a PanDA compute queue configuration.
    Stores the queue name and full configuration as JSON.
    """
    queue_name = models.CharField(max_length=100, unique=True, primary_key=True)
    site = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=50, default='active')
    queue_type = models.CharField(max_length=50, blank=True)
    config_data = models.JSONField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'swf_panda_queues'
        ordering = ['queue_name']
        verbose_name = 'PanDA Queue'
        verbose_name_plural = 'PanDA Queues'
    
    def __str__(self):
        return self.queue_name

    @property
    def is_site_record(self):
        return bool(self.queue_name and self.queue_name == self.site)


class AIContent(models.Model):
    """Append-only AI assessment content for production objects.

    Subject references are string keys, not foreign keys, so AI content can
    assess local rows, PanDA-native objects, queues/sites, Rucio objects, or
    future production entities through one table.
    """
    subject_type = models.CharField(max_length=100, db_index=True)
    subject_key = models.CharField(max_length=500, db_index=True)
    subject_label = models.CharField(max_length=500, blank=True, default='')
    subject_url = models.CharField(max_length=500, blank=True, default='')
    username = models.CharField(max_length=100)
    ai = models.CharField(max_length=100)
    assessment = models.TextField()
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'swf_ai_content'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['subject_type', 'subject_key', 'created_at']),
            models.Index(fields=['username', 'created_at']),
        ]
        verbose_name = 'AI Content'
        verbose_name_plural = 'AI Content'

    def __str__(self):
        return f"{self.subject_type}:{self.subject_key} ({self.ai})"


class RucioEndpoint(models.Model):
    """
    Represents a Rucio DDM (Distributed Data Management) endpoint configuration.
    Stores the endpoint name and full configuration as JSON.
    """
    endpoint_name = models.CharField(max_length=100, unique=True, primary_key=True)
    site = models.CharField(max_length=100, blank=True)
    endpoint_type = models.CharField(max_length=50, blank=True)
    is_tape = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    config_data = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'swf_rucio_endpoints'
        ordering = ['endpoint_name']
        verbose_name = 'Rucio Endpoint'
        verbose_name_plural = 'Rucio Endpoints'
    
    def __str__(self):
        return self.endpoint_name


class EpicProdJob(models.Model):
    """
    ePIC production interpretation of a PanDA job.

    PanDA remains the source for scheduler state. This table stores the
    production-facing diagnosis: derived phase, concise failure reason, and
    extensible parsed job history for the operator pages.
    """
    pandaid = models.BigIntegerField(primary_key=True)
    jeditaskid = models.BigIntegerField(null=True, blank=True, db_index=True)
    prod_task = models.ForeignKey(
        'pcs.ProdTask',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='epicprod_jobs',
    )
    seq_number = models.IntegerField(null=True, blank=True, db_index=True)
    job_index = models.IntegerField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=40, blank=True, default='', db_index=True)
    phase = models.CharField(max_length=80, blank=True, default='', db_index=True)
    failure_summary = models.TextField(blank=True, default='')
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_refreshed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'swf_epicprod_jobs'
        ordering = ['-pandaid']
        indexes = [
            models.Index(fields=['jeditaskid', 'seq_number']),
            models.Index(fields=['prod_task', 'status']),
            models.Index(fields=['phase', 'status']),
        ]

    def __str__(self):
        return f"EpicProd job {self.pandaid}"


class EpicProdFile(models.Model):
    """
    Expected and observed files for ePIC production jobs.

    Expected rows are generated from the same submission manifest/environment
    contract the payload uses. Observed rows/status are later updated from
    PanDA, payload logs, and cached Rucio state.
    """
    ROLE_CHOICES = [
        ('input', 'Input'),
        ('output', 'Output'),
        ('log', 'Log'),
    ]
    STATUS_CHOICES = [
        ('expected', 'Expected'),
        ('produced_local', 'Produced locally'),
        ('validated', 'Validated'),
        ('registered', 'Registered'),
        ('failed', 'Failed'),
        ('conflict', 'Conflict'),
        ('missing', 'Missing'),
        ('unknown', 'Unknown'),
    ]

    prod_task = models.ForeignKey(
        'pcs.ProdTask',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='epicprod_files',
    )
    job = models.ForeignKey(
        EpicProdJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='files',
    )
    jeditaskid = models.BigIntegerField(null=True, blank=True, db_index=True)
    pandaid = models.BigIntegerField(null=True, blank=True, db_index=True)
    seq_number = models.IntegerField(null=True, blank=True, db_index=True)
    job_index = models.IntegerField(null=True, blank=True, db_index=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, db_index=True)
    stage = models.CharField(max_length=40, blank=True, default='', db_index=True)
    scope = models.CharField(max_length=100, blank=True, default='', db_index=True)
    dataset_name = models.CharField(max_length=1024, blank=True, default='')
    did_name = models.CharField(max_length=1024, blank=True, default='', db_index=True)
    lfn = models.CharField(max_length=512, blank=True, default='')
    rse_expected = models.CharField(max_length=100, blank=True, default='')
    status = models.CharField(
        max_length=40,
        choices=STATUS_CHOICES,
        default='expected',
        db_index=True,
    )
    status_detail = models.TextField(blank=True, default='')
    bytes = models.BigIntegerField(null=True, blank=True)
    checksum = models.CharField(max_length=128, blank=True, default='')
    source = models.CharField(max_length=80, blank=True, default='', db_index=True)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_epicprod_files'
        ordering = ['jeditaskid', 'seq_number', 'role', 'stage', 'lfn']
        indexes = [
            models.Index(fields=['prod_task', 'role', 'stage']),
            models.Index(fields=['jeditaskid', 'seq_number']),
            models.Index(fields=['pandaid', 'role', 'stage']),
            models.Index(fields=['scope', 'did_name']),
            models.Index(fields=['status', 'stage']),
        ]

    def __str__(self):
        return self.did_name or self.lfn or f"EpicProd file {self.pk}"


class SystemStatus(models.Model):
    """Current cached system status for operator-facing monitor pages."""

    STATUS_CHOICES = [
        ('ok', 'OK'),
        ('warning', 'Warning'),
        ('error', 'Error'),
        ('unknown', 'Unknown'),
    ]

    name = models.CharField(max_length=120, unique=True)
    category = models.CharField(max_length=80, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='unknown',
        db_index=True,
    )
    summary = models.TextField(blank=True, default='')
    data = models.JSONField(default=dict, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_system_status'
        ordering = ['category', 'name']
        indexes = [
            models.Index(fields=['category', 'status']),
            models.Index(fields=['status', 'checked_at']),
        ]

    def __str__(self):
        return f"{self.name}: {self.status}"


class SystemStatusHistory(models.Model):
    """Append-only status observations for later incident/lifecycle review."""

    name = models.CharField(max_length=120, db_index=True)
    category = models.CharField(max_length=80, db_index=True)
    status = models.CharField(max_length=20, db_index=True)
    summary = models.TextField(blank=True, default='')
    data = models.JSONField(default=dict, blank=True)
    checked_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'swf_system_status_history'
        ordering = ['-checked_at', 'name']
        indexes = [
            models.Index(fields=['name', 'checked_at']),
            models.Index(fields=['category', 'checked_at']),
            models.Index(fields=['status', 'checked_at']),
        ]

    def __str__(self):
        return f"{self.checked_at} {self.name}: {self.status}"


class AIMemory(models.Model):
    """
    AI dialogue history for cross-session context.

    Records exchanges between developers and AI assistants (Claude Code)
    to enable context continuity across sessions. Opt-in via SWF_DIALOGUE_TURNS env var.
    """
    id = models.AutoField(primary_key=True)
    username = models.CharField(max_length=100, db_index=True,
                                help_text="Developer username")
    session_id = models.CharField(max_length=255, db_index=True,
                                  help_text="Claude Code session ID")
    role = models.CharField(max_length=20,
                           help_text="'user' or 'assistant'")
    content = models.TextField(help_text="Message content")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # Optional context
    namespace = models.CharField(max_length=100, null=True, blank=True,
                                help_text="Testbed namespace if applicable")
    project_path = models.CharField(max_length=500, null=True, blank=True,
                                   help_text="Project directory path")

    class Meta:
        db_table = 'swf_ai_memory'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['username', 'created_at']),
        ]

    def __str__(self):
        preview = self.content[:50] + '...' if len(self.content) > 50 else self.content
        return f"{self.username}/{self.role}: {preview}"


class DataProvenance(models.Model):
    """
    Data Provenance ID (DPID) — tracks every MCP tool call made by the bot.
    Provides an independent verification that data in a bot response
    came from a real tool call, not LLM fabrication.
    """
    dpid = models.CharField(max_length=12, unique=True, db_index=True)
    tool_name = models.CharField(max_length=100)
    tool_args = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'swf_data_provenance'
        ordering = ['-created_at']

    def __str__(self):
        return f"DPID:{self.dpid} {self.tool_name}"


class PandaTaskOperation(models.Model):
    """Durable request and verified outcome for a PanDA task operation."""

    OPERATION_CHOICES = [
        ('pause', 'Pause'),
        ('resume', 'Resume'),
        ('retry_failures', 'Retry failed jobs'),
        ('finish', 'Stop and finish task'),
        ('reassign', 'Move remaining work'),
    ]
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('running', 'Running'),
        ('accepted', 'Accepted by PanDA'),
        ('verified', 'Verified'),
        ('failed', 'Failed'),
        ('timeout', 'Timed out'),
        ('unverified', 'Accepted but unverified'),
    ]
    PENDING_STATUSES = ('queued', 'running', 'accepted')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    jedi_task_id = models.BigIntegerField(db_index=True)
    task_name = models.CharField(max_length=500, blank=True, default='')
    operation = models.CharField(max_length=20, choices=OPERATION_CHOICES)
    source = models.CharField(max_length=40, default='manual')
    requested_by = models.CharField(max_length=100, blank=True, default='')
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='queued', db_index=True)
    diagnostic = models.TextField(blank=True, default='')
    observed_status = models.CharField(max_length=50, blank=True, default='')
    evidence = models.JSONField(default=dict, blank=True)
    requested_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_panda_task_operation'
        ordering = ['-requested_at']
        indexes = [
            models.Index(fields=['jedi_task_id', 'requested_at'],
                         name='swf_panda_t_jedi_ta_709a65_idx'),
            models.Index(fields=['status', 'requested_at'],
                         name='swf_panda_t_status_39c5b0_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['jedi_task_id'],
                condition=models.Q(status__in=('queued', 'running', 'accepted')),
                name='uniq_pending_panda_task_operation',
            ),
        ]

    @property
    def is_pending(self):
        return self.status in self.PENDING_STATUSES

    def __str__(self):
        return f"{self.operation} PanDA task {self.jedi_task_id}: {self.status}"


class CapcomNotice(models.Model):
    """One discrete SWF event, buffered for feed consumers that poll
    /api/capcom/notices/ from their own side. External feed systems hold
    the poll credential story entirely on their side; no external
    credential lives in SWF (viewdir/capcom.py module docstring).

    The buffer is per-subscriber (docs/NOTICE_ROUTING.md): ``subscriber``
    names the consumer the row is buffered for, defaulting to the
    original single consumer."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    subscriber = models.CharField(max_length=100, default='capcom',
                                  db_index=True)
    source = models.CharField(max_length=100)
    severity = models.CharField(max_length=20, default='info')
    title = models.CharField(max_length=300)
    detail = models.TextField(blank=True, default='')
    url = models.CharField(max_length=500, blank=True, default='')
    dedup_key = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        db_table = 'swf_capcom_notice'
        ordering = ['created_at']

    def __str__(self):
        return f"[{self.source}] {self.title}"


class NoticeSubscription(models.Model):
    """One consumer-registered subscription to named action-stream events
    (docs/NOTICE_ROUTING.md). The emitting code never names recipients;
    consumers register interest here through /api/notices/subscriptions/
    and the router delivers matching events per ``delivery``: ``buffer``
    writes a CapcomNotice row tagged with ``subscriber``; push plugins
    are named delivery modes added as they come."""

    subscriber = models.CharField(max_length=100, db_index=True)
    event = models.CharField(
        max_length=200,
        help_text="Action-stream event name; a trailing * matches a prefix")
    filters = models.JSONField(
        default=dict, blank=True,
        help_text="Equality matches over the event's structured fields")
    delivery = models.CharField(max_length=50, default='buffer')
    enabled = models.BooleanField(default=True)
    created_by = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_notice_subscription'
        ordering = ['subscriber', 'event']
        constraints = [
            models.UniqueConstraint(
                fields=['subscriber', 'event'],
                name='swf_notice_subscription_unique',
            ),
        ]

    def __str__(self):
        return f"{self.subscriber} ← {self.event}"


class CachedProduct(models.Model):
    """One expensive-to-build product, served stale-while-revalidate.

    The uniform long-build caching store (docs/CACHED_PRODUCTS.md): a
    request always serves ``value`` immediately with its ``built_at``;
    rebuilds happen behind the request or on explicit update, with
    ``building_since`` as the cross-worker in-flight lock.
    """
    key = models.CharField(max_length=300, unique=True)
    value = models.JSONField(default=dict)
    built_at = models.DateTimeField(null=True, blank=True)
    build_seconds = models.FloatField(null=True, blank=True)
    building_since = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_cached_product'

    def __str__(self):
        return self.key


class HarvesterWorkerRecord(models.Model):
    """Our copy of a harvester worker record (one batch allocation) from
    PanDA's ``harvester_workers``, which drops each row three months after
    its last update. Copied nightly for the queues whose allocations the
    allocation page draws (docs: swf-epicprod EPICPROD_OPS.md, Harvester
    worker records); the allocation timeline reads it once PanDA no longer
    has the row. ``record`` is the whole PanDA row but the JDL."""
    harvesterid = models.CharField(max_length=50)
    workerid = models.BigIntegerField()
    computingsite = models.CharField(max_length=128, db_index=True)
    status = models.CharField(max_length=80, blank=True, default='')
    batchid = models.CharField(max_length=80, blank=True, default='')
    ncore = models.IntegerField(null=True, blank=True)
    submittime = models.DateTimeField(null=True, blank=True)
    starttime = models.DateTimeField(null=True, blank=True)
    endtime = models.DateTimeField(null=True, blank=True)
    lastupdate = models.DateTimeField(null=True, blank=True)
    record = models.JSONField(default=dict)
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_harvester_worker_record'
        unique_together = [('harvesterid', 'workerid')]

    def __str__(self):
        return f'{self.harvesterid}/{self.workerid}'


class ErrorCorrectionRule(models.Model):
    """Label-reliability rule of the error-correction root
    (docs/ERROR_ATTRIBUTION.md): a job error label matching
    component x code x diagnostic substring is untrustworthy. Every
    error-presentation reader applies corrections on the way out —
    the corrected reading (refined by the payload exit codes of the
    matched jobs) leads, and the original label stays visible.
    Recorded history is never rewritten."""
    component = models.CharField(
        max_length=20,
        help_text='Error component: pilot, executor, ddm, brokerage, '
                  'dispatcher, supervisor, or taskbuffer')
    code = models.IntegerField(help_text='Error code within the component')
    diag_substring = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Substring of the diagnostic text; empty matches '
                  'every diagnostic of the component and code')
    queue_scope = models.CharField(
        max_length=120, blank=True, default='',
        help_text='Optional computingsite LIKE pattern; empty = every queue')
    corrected_label = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Fallback reading when no payload exit code refines '
                  'the correction')
    note = models.TextField(blank=True, default='')
    evidence_url = models.CharField(max_length=500, blank=True, default='')
    active = models.BooleanField(default=True)
    created_by = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_error_correction_rule'

    def __str__(self):
        return (f'{self.component}:{self.code} '
                f'~"{self.diag_substring}"'
                + (f' @{self.queue_scope}' if self.queue_scope else ''))


class CrashSignature(models.Model):
    """A payload crash signature of the segfault catalog (swf-epicprod
    docs/SEGFAULT_DIAGNOSIS.md): the crashed jobs of the inventory
    (EpicProdJob rows with phase payload_crash) grouped at record level
    by exit code and PanDA task, promoted to trace level when a crashing
    frame is read, carrying the class reading from the record, the
    configuration, the sites, the loss, the trace, the reproductions
    and the diagnosis, from first sighting to a verdict."""
    LEVELS = (('record', 'record'), ('trace', 'trace'),
              ('reproduction', 'reproduction'))
    CLASSES = (('storm', 'storm'), ('configuration_dead', 'configuration dead'),
               ('sparse', 'sparse'), ('abort', 'abort'), ('mixed', 'mixed'),
               ('memory', 'memory'))
    STATUSES = (('new', 'new'), ('digging', 'digging'), ('traced', 'traced'),
                ('reproducing', 'reproducing'), ('reproduced', 'reproduced'),
                ('not_reproduced', 'not reproduced'), ('diagnosed', 'diagnosed'),
                ('handed_off', 'handed off'), ('fixed', 'fixed'),
                ('accepted', 'accepted'))
    key = models.CharField(
        max_length=120, unique=True,
        help_text="'exit139:task38661' at record level, "
                  "'exit139:frame:<sha>' at trace level")
    level = models.CharField(max_length=20, choices=LEVELS, default='record')
    exit_code = models.IntegerField(db_index=True)
    signal = models.IntegerField()
    class_hint = models.CharField(max_length=30, choices=CLASSES,
                                  default='mixed', db_index=True)
    tasks = models.JSONField(
        default=list, blank=True,
        help_text='[{jeditaskid, taskname, crashes, finished, failed, '
                  'first_seen, last_seen}]')
    configuration = models.JSONField(
        default=dict, blank=True,
        help_text='campaign, edition, process family, ProdConfig, '
                  'container image, detector version, payload version')
    sites = models.JSONField(default=list, blank=True,
                             help_text='[{site, crashes, hosts}]')
    crashes = models.IntegerField(default=0)
    rate = models.FloatField(null=True, blank=True,
                             help_text='crashes over finished plus failed')
    minutes_p10 = models.FloatField(null=True, blank=True)
    minutes_p50 = models.FloatField(null=True, blank=True)
    first_seen = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True, db_index=True)
    rows_lost = models.IntegerField(
        null=True, blank=True,
        help_text='crashed rows with no delivered output in any attempt')
    events_lost = models.IntegerField(null=True, blank=True)
    trace = models.JSONField(
        default=dict, blank=True,
        help_text='program, stage, top frames, source job, trace_status')
    reproduction = models.JSONField(
        default=list, blank=True,
        help_text='[{pandaid, queue, jedi_task_id, outcome, minutes, '
                  'verdict_time}]')
    status = models.CharField(max_length=20, choices=STATUSES, default='new',
                              db_index=True)
    verdict = models.TextField(blank=True, default='')
    assessment_ids = models.JSONField(default=list, blank=True)
    package = models.JSONField(default=dict, blank=True,
                               help_text='path or URL of the reproduction '
                                         'package, built time')
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'swf_crash_signatures'
        ordering = ['-crashes']

    def __str__(self):
        return f'{self.key} ({self.class_hint}, {self.crashes} crashes)'


# Import workflow models to register them with Django
from .workflow_models import (
    STFWorkflow,
    AgentWorkflowStage,
    WorkflowMessage,
    DAQState,
    DAQSubstate,
    WorkflowStatus,
    AgentType,
)
