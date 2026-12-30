from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    SystemAgentViewSet, AppLogViewSet, LogSummaryView,
    STFWorkflowViewSet, AgentWorkflowStageViewSet, WorkflowMessageViewSet,
    RunViewSet, StfFileViewSet, SubscriberViewSet, FastMonFileViewSet,
    WorkflowDefinitionViewSet, WorkflowExecutionViewSet,
    TFSliceViewSet, WorkerViewSet, RunStateViewSet, SystemStateEventViewSet,
    get_next_run_number, get_next_agent_id, get_next_workflow_execution_id,
    ensure_namespace,
    ai_memory_record, ai_memory_load, dpid_verify, panda_slash_command,
    jev_slash_command,
    users_list,
)
from .host_reports import host_report
from .worker_disk_space import worker_disk_space
from .sse_views import sse_message_stream, sse_status
from .panda import api as panda_api
from .panda.corun_callback import corun_callback
from .viewdir.authority_api import user_authority, user_name
from .viewdir.user_admin import user_rights_set
from .viewdir.capcom import (capcom_notice_ingest, capcom_notices,
                             capcom_state, capcom_user_state,
                             NoticeSubscriptionViewSet)
from .viewdir.declared_api import declared_state, node_guard_exclusion, storage_doors
from .viewdir.snapper_api import (snapper_changes_between,
                                  snapper_component_history, snapper_context,
                                  snapper_cut_summary, snapper_latest,
                                  snapper_series, snapper_state_at,
                                  system_status_history,
                                  segfault_catalog_api,
                                  segfault_delegate_api,
                                  segfault_delegation_reply_api,
                                  segfault_delegations_api,
                                  segfault_findings_api,
                                  segfault_signature_api)
from .viewdir.snapper_episodes_api import (episode_detail_view,
                                           episodes_append, episodes_close,
                                           episodes_list_view, episodes_open)

router = DefaultRouter()
router.register(r'systemagents', SystemAgentViewSet, basename='systemagent')
router.register(r'logs', AppLogViewSet, basename='applog')
router.register(r'workflows', STFWorkflowViewSet, basename='stfworkflow')
router.register(r'workflow-stages', AgentWorkflowStageViewSet, basename='agentworkflowstage')
router.register(r'workflow-messages', WorkflowMessageViewSet, basename='workflowmessage')
router.register(r'runs', RunViewSet, basename='run')
router.register(r'stf-files', StfFileViewSet, basename='stffile')
router.register(r'subscribers', SubscriberViewSet, basename='subscriber')
router.register(r'fastmon-files', FastMonFileViewSet, basename='fastmonfile')
router.register(r'workflow-definitions', WorkflowDefinitionViewSet, basename='workflowdefinition')
router.register(r'workflow-executions', WorkflowExecutionViewSet, basename='workflowexecution')

# Fast Processing API endpoints
router.register(r'tf-slices', TFSliceViewSet, basename='tfslice')
router.register(r'workers', WorkerViewSet, basename='worker')
router.register(r'run-states', RunStateViewSet, basename='runstate')
router.register(r'system-state-events', SystemStateEventViewSet, basename='systemstateevent')
router.register(r'notices/subscriptions', NoticeSubscriptionViewSet, basename='noticesubscription')

urlpatterns = [
    path('logs/summary/', LogSummaryView.as_view(), name='log-summary'),
    path('state/next-run-number/', get_next_run_number, name='get-next-run-number'),
    path('state/next-agent-id/', get_next_agent_id, name='get-next-agent-id'),
    path('state/next-workflow-execution-id/', get_next_workflow_execution_id, name='get-next-workflow-execution-id'),
    path('namespaces/ensure/', ensure_namespace, name='ensure-namespace'),
    path('ai-memory/record/', ai_memory_record, name='ai-memory-record'),
    path('ai-memory/', ai_memory_load, name='ai-memory-load'),
    path('dpid/verify/', dpid_verify, name='dpid-verify'),
    path('slash/panda/', panda_slash_command, name='panda-slash-command'),
    path('slash/jev/', jev_slash_command, name='jev-slash-command'),
    path('corun-callback/', corun_callback, name='corun-callback'),
    # Host reporters push what only their own host can see
    # (docs/OSG_SUBMIT_REPORTER.md).
    path('host-reports/<str:host>/', host_report, name='host-report'),
    path('worker-disk-space/', worker_disk_space, name='worker-disk-space'),
    # PanDA REST API — read-only JSON for external consumers.
    # See monitor_app/panda/api.py.
    path('panda/tasks/', panda_api.tasks_list, name='panda-api-tasks-list'),
    path('panda/tasks/<int:jeditaskid>/', panda_api.task_detail, name='panda-api-task-detail'),
    path('panda/tasks/<int:jeditaskid>/operations/',
         panda_api.task_operation_request,
         name='panda-task-operation-request'),
    path('panda/task-operations/',
         panda_api.task_operations_request,
         name='panda-task-operations-request'),
    path('panda/task-operations/<uuid:operation_id>/',
         panda_api.task_operation_detail,
         name='panda-task-operation-detail'),
    path('panda/task-operations/<uuid:operation_id>/state/',
         panda_api.task_operation_update,
         name='panda-task-operation-update'),
    # Removing datasets from a disk RSE (panda/rse_deletions.py).
    path('panda/rse-deletions/',
         panda_api.rse_deletion_request,
         name='panda-rse-deletion-request'),
    path('panda/rse-deletions/<uuid:deletion_id>/',
         panda_api.rse_deletion_detail,
         name='panda-rse-deletion-detail'),
    path('panda/rse-deletions/<uuid:deletion_id>/execute/',
         panda_api.rse_deletion_execute,
         name='panda-rse-deletion-execute'),
    path('panda/jobs/', panda_api.jobs_list, name='panda-api-jobs-list'),
    path('panda/activity/', panda_api.activity, name='panda-api-activity'),
    path('panda/harvester-instances/', panda_api.harvester_instances,
         name='panda-api-harvester-instances'),
    path('panda/queue-supply/', panda_api.queue_supply,
         name='panda-api-queue-supply'),
    path('panda/pilot-supply/', panda_api.pilot_supply,
         name='panda-api-pilot-supply'),
    path('panda/image-mismatch/', panda_api.image_mismatch,
         name='panda-api-image-mismatch'),
    path('panda/seconds-per-event/', panda_api.seconds_per_event, name='panda-api-seconds-per-event'),
    path('users/', users_list, name='users-list'),
    # Who may act on the system, written by swf-remote at sign-in
    # (docs/AUTHORITY.md).
    path('user-authority/', user_authority, name='user-authority'),
    path('user-name/', user_name, name='user-name'),
    path('user-rights/', user_rights_set, name='user-rights'),
    # Episode ingest (token-authenticated writes from the episode
    # builder agent) and read surfaces; snapper_episodes_api.py.
    path('snapper/episodes/open/', episodes_open, name='snapper-episodes-open'),
    path('snapper/episodes/append/', episodes_append,
         name='snapper-episodes-append'),
    path('snapper/episodes/close/', episodes_close,
         name='snapper-episodes-close'),
    path('snapper/<str:scope>/episodes/', episodes_list_view,
         name='snapper-episodes-list'),
    path('snapper/<str:scope>/episodes/<str:episode_id>/',
         episode_detail_view, name='snapper-episode-detail'),
    path('snapper/<str:scope>/latest/', snapper_latest,
         name='snapper-latest'),
    path('snapper/<str:scope>/state-at/', snapper_state_at,
         name='snapper-state-at'),
    path('snapper/<str:scope>/history/', snapper_component_history,
         name='snapper-component-history'),
    path('snapper/<str:scope>/changes/', snapper_changes_between,
         name='snapper-changes-between'),
    path('snapper/<str:scope>/context/', snapper_context,
         name='snapper-context'),
    path('snapper/<str:scope>/series/', snapper_series,
         name='snapper-series'),
    path('snapper/<str:scope>/cut-summary/', snapper_cut_summary,
         name='snapper-cut-summary'),
    path('system-status/history/', system_status_history,
         name='system-status-history'),
    path('segfaults/', segfault_catalog_api, name='segfault-catalog'),
    path('segfaults/findings/', segfault_findings_api, name='segfault-findings'),
    path('segfaults/findings/<str:name>/delegations/', segfault_delegate_api,
         name='segfault-delegate'),
    path('segfaults/findings/<str:name>/delegations/<str:delegation_id>/',
         segfault_delegation_reply_api, name='segfault-delegation-reply'),
    path('segfaults/delegations/', segfault_delegations_api, name='segfault-delegations'),
    path('segfaults/<str:key>/', segfault_signature_api,
         name='segfault-signature'),
    path('capcom/state/', capcom_state, name='capcom-state'),
    path('capcom/user-state/', capcom_user_state, name='capcom-user-state'),
    path('capcom/notices/', capcom_notices, name='capcom-notices'),
    # The declared record for out-of-process readers (the site canary's
    # provider): CONTINUOUS_PRODUCTION.md, Declared downtime.
    path('declared/', declared_state, name='declared-state'),
    # The node guard's published exclusion (site-canary docs/NODE_GUARD.md,
    # Actuation): what the cycle puts on the bucket's pilot prefix.
    path('storage-doors/', storage_doors, name='storage-doors'),
    path('node-guard/exclusion/', node_guard_exclusion, name='node-guard-exclusion'),
    path('capcom/notices/ingest/', capcom_notice_ingest,
         name='capcom-notice-ingest'),
    path('messages/stream/', sse_message_stream, name='sse-message-stream'),
    path('messages/stream/status/', sse_status, name='sse-stream-status'),
    path('', include(router.urls)),
]
