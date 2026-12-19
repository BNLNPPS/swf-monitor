from django.urls import path, include
from . import alarm_views
from .physics_live import physics_live
from .viewdir.user_admin import user_admin_page
from .views import (
    home,
    authenticated_home,
    about,
    index,
    system_agent_create,
    system_agent_update,
    system_agent_delete,
    account_view,
    log_summary,
    log_summary_datatable_ajax,
    live_policy,
    epicprod_live,
    log_list,
    log_detail,
    logs_datatable_ajax,
    get_log_filter_counts,
    runs_datatable_ajax,
    stf_files_datatable_ajax,
    database_tables_list,
    database_tables_datatable_ajax,
    database_table_list,
    database_table_datatable_ajax,
    runs_list,
    run_detail,
    stf_files_list,
    stf_file_detail,
    subscribers_list,
    subscriber_detail,
    # Workflow views
    workflow_detail,
    workflow_agents_list,
    agent_detail,
    namespace_detail,
    message_detail,
    workflow_messages,
    workflow_realtime_data_api,
    workflow_datatable_ajax,
    workflow_agents_datatable_ajax,
    workflow_messages_datatable_ajax,
    get_workflow_messages_filter_counts,
    subscribers_datatable_ajax,
    get_subscribers_filter_counts,
    persistent_state_view,
    # PanDA and Rucio views
    panda_queues_list,
    panda_queues_datatable_ajax,
    panda_queue_detail,
    panda_queue_json,
    rucio_endpoints_list,
    rucio_endpoints_datatable_ajax,
    rucio_endpoint_detail,
    rucio_endpoint_json,
    panda_queues_all_json,
    rucio_endpoints_all_json,
    update_panda_queues_from_github,
    update_rucio_endpoints_from_github,
    mcp_health,
    panda_hub, prod_hub, testbed_hub,
    ai_content_list,
    ai_content_detail,
    ai_content_by_name,
    ai_content_body,
    ai_content_legacy_detail,
    ai_content_legacy_body,
    ai_content_set_quality,
)

# Import PanDA database views from new dedicated module
from .viewdir.panda_database import (
    panda_database_tables_list,
    panda_database_tables_datatable_ajax,
    panda_database_table_list,
    panda_database_table_datatable_ajax,
    panda_database_table_row_detail,
)

from .viewdir.compute_efficiency import compute_efficiency, compute_efficiency_data

# Import PanDA production monitor views
from .viewdir.pandamon import (
    panda_activity,
    compute_usage,
    compute_usage_data,
    panda_jobs_list,
    panda_jobs_datatable_ajax,
    panda_jobs_filter_counts,
    panda_tasks_list,
    panda_tasks_datatable_ajax,
    panda_tasks_filter_counts,
    panda_job_detail,
    epicprod_job_refresh,
    panda_task_detail,
    panda_errors_list,
    panda_errors_datatable_ajax,
    panda_segfaults,
    panda_segfault_detail,
    panda_segfault_findings,
    panda_segfault_delegate,
    panda_segfault_delegation_reply,
    panda_segfault_delegated,
    panda_segfault_reproductions,
    panda_segfault_dig,
    panda_segfault_reproduce,
    panda_segfault_package,
    panda_segfault_diagnose,
    panda_diagnostics_list,
    panda_diagnostics_datatable_ajax,
    panda_view_text,
    panda_payload_log,
    panda_payload_report,
    panda_node_declines,
    panda_batch_record,
    panda_harvester_stdout,
    panda_allocation_detail,
    epic_queues_list,
    epic_queue_detail,
    epic_queue_description_update,
)

from .viewdir.system_status import (
    sysconfig_save,
    system_status_json,
    system_status_page,
    system_status_refresh,
)

# Import iDDS database views from new dedicated module
from .viewdir.analysis import analysis_view
from .viewdir.panda_census import panda_queue_census_json
from .viewdir.comp_snapshot import comp_snapshot_json
from .viewdir.worker_admission import worker_admission, osg_image_demand
from .viewdir.prod_dashboard import prod_dashboard, task_resources_json
from .viewdir.snapper_api import snapper_series as dashboard_history
from .viewdir.panda_node_guard import (panda_node_guard, panda_node_guard_json,
                                       panda_node_guard_set)
from .viewdir.panda_storage_doors import panda_storage_doors
from .viewdir.panda_rse_deletion import panda_rse_deletion
from pcs.views import front_page as panda_front
from .viewdir.idds_database import (
    idds_database_tables_list,
    idds_database_tables_datatable_ajax,
    idds_database_table_list,
    idds_database_table_datatable_ajax,
)
from .fastmon_views import (
    fastmon_files_list,
    fastmon_files_datatable_ajax,
)
from .tf_slices_views import (
    tf_slices_list,
    tf_slices_datatable_ajax,
    tf_slice_json,
)
from .workflow_views import (
    workflows_home,
    workflow_definitions_list,
    workflow_definitions_datatable_ajax,
    workflow_definitions_filter_counts,
    workflow_executions_list,
    workflow_executions_datatable_ajax,
    workflow_executions_filter_counts,
    workflow_definition_detail,
    workflow_execution_detail,
    namespaces_list,
    namespaces_datatable_ajax,
)

app_name = 'monitor_app'

urlpatterns = [
    path('', home, name='home'),
    path('api/mcp-health/', mcp_health, name='mcp_health'),
    path('dashboard/', index, name='index'),
    path('about/', about, name='about'),
    path('create/', system_agent_create, name='system_agent_create'),
    path('<int:pk>/update/', system_agent_update, name='system_agent_update'),
    path('system_agents/<int:pk>/delete/', system_agent_delete, name='system_agent_delete'),
    path('account/', account_view, name='account'),
    # Who may act on the system (docs/AUTHORITY.md).
    path('users/admin/', user_admin_page, name='user_admin'),
    path('logs/summary/', log_summary, name='log_summary'),
    path('logs/summary/datatable/', log_summary_datatable_ajax, name='log_summary_datatable_ajax'),
    path('logs/', log_list, name='log_list'),
    path('logs/live-policy/', live_policy, name='live_policy'),
    path('logs/epicprod-live/', epicprod_live, name='epicprod_live'),
    path('logs/physics-live/', physics_live, name='physics_live'),
    path('logs/<int:log_id>/', log_detail, name='log_detail'),
    path('logs/datatable/', logs_datatable_ajax, name='logs_datatable_ajax'),
    path('logs/filter-counts/', get_log_filter_counts, name='log_filter_counts'),
    path('home/', authenticated_home, name='authenticated_home'),
    path('database/', database_tables_list, name='database_tables_list'),
    path('database/datatable/', database_tables_datatable_ajax, name='database_tables_datatable_ajax'),
    path('database/<str:table_name>/', database_table_list, name='database_table_list'),
    path('database/<str:table_name>/datatable/', database_table_datatable_ajax, name='database_table_datatable_ajax'),
    
    # SWF Data Model URLs
    path('runs/', runs_list, name='runs_list'),
    path('runs/datatable/', runs_datatable_ajax, name='runs_datatable_ajax'),
    path('runs/<int:run_number>/', run_detail, name='run_detail'),
    path('stf-files/', stf_files_list, name='stf_files_list'),
    path('stf-files/datatable/', stf_files_datatable_ajax, name='stf_files_datatable_ajax'),
    path('stf-files/<uuid:file_id>/', stf_file_detail, name='stf_file_detail'),

    # FastMon Files (Time Frames)
    path('fastmon-files/', fastmon_files_list, name='fastmon_files_list'),
    path('fastmon-files/datatable/', fastmon_files_datatable_ajax, name='fastmon_files_datatable_ajax'),

    # TF Slices (Fast Processing)
    path('tf-slices/', tf_slices_list, name='tf_slices_list'),
    path('tf-slices/datatable/', tf_slices_datatable_ajax, name='tf_slices_datatable_ajax'),
    path('tf-slices/<int:pk>/<str:field>/', tf_slice_json, name='tf_slice_json'),

    path('subscribers/', subscribers_list, name='subscribers_list'),
    path('subscribers/datatable/', subscribers_datatable_ajax, name='subscribers_datatable_ajax'),
    path('subscribers/filter-counts/', get_subscribers_filter_counts, name='subscribers_filter_counts'),
    path('subscribers/<int:subscriber_id>/', subscriber_detail, name='subscriber_detail'),

    # Workflow URLs
    path('workflow/list/datatable/', workflow_datatable_ajax, name='workflow_datatable_ajax'),
    path('workflow/<uuid:workflow_id>/', workflow_detail, name='workflow_detail'),
    path('workflow/agents/', workflow_agents_list, name='workflow_agents_list'),
    path('workflow/agents/datatable/', workflow_agents_datatable_ajax, name='workflow_agents_datatable_ajax'),
    path('workflow/agents/<str:instance_name>/', agent_detail, name='agent_detail'),
    path('workflow/namespaces/<str:namespace>/', namespace_detail, name='namespace_detail'),
    path('workflow/messages/', workflow_messages, name='workflow_messages'),
    path('workflow/messages/<uuid:message_id>/', message_detail, name='message_detail'),
    path('workflow/messages/datatable/', workflow_messages_datatable_ajax, name='workflow_messages_datatable_ajax'),
    path('workflow/messages/filter-counts/', get_workflow_messages_filter_counts, name='workflow_messages_filter_counts'),
    path('workflow/api/realtime-data/', workflow_realtime_data_api, name='workflow_realtime_data_api'),

    # Workflow Management
    path('workflows/', workflows_home, name='workflows_home'),

    # Workflow Definitions and Executions
    path('workflow-definitions/', workflow_definitions_list, name='workflow_definitions_list'),
    path('workflow-definitions/datatable/', workflow_definitions_datatable_ajax, name='workflow_definitions_datatable_ajax'),
    path('workflow-definitions/filter-counts/', workflow_definitions_filter_counts, name='workflow_definitions_filter_counts'),
    path('workflow-definitions/<str:workflow_name>/<str:version>/', workflow_definition_detail, name='workflow_definition_detail'),
    path('workflow-executions/', workflow_executions_list, name='workflow_executions_list'),
    path('workflow-executions/datatable/', workflow_executions_datatable_ajax, name='workflow_executions_datatable_ajax'),
    path('workflow-executions/filter-counts/', workflow_executions_filter_counts, name='workflow_executions_filter_counts'),
    path('workflow-executions/<str:execution_id>/', workflow_execution_detail, name='workflow_execution_detail'),

    # Namespaces
    path('namespaces/', namespaces_list, name='namespaces_list'),
    path('namespaces/datatable/', namespaces_datatable_ajax, name='namespaces_datatable_ajax'),

    # System State
    path('persistent-state/', persistent_state_view, name='persistent_state'),
    path('analysis/', analysis_view, name='analysis'),
    path('panda/system/', system_status_page, name='system_status'),
    path('panda/system/status.json', system_status_json, name='system_status_json'),
    path('panda/system/refresh/', system_status_refresh, name='system_status_refresh'),
    path('system/', system_status_page, name='system_status_root'),
    path('system/status.json', system_status_json, name='system_status_json_root'),
    path('system/refresh/', system_status_refresh, name='system_status_refresh_root'),
    path('system/sysconfig/', sysconfig_save, name='sysconfig_save'),

    # Snapper (state history) is mounted at the project level from the
    # snapper_ai package; scopes and cards register in snapper_providers.
    
    # PanDA Queues
    path('panda-queues/', panda_queues_list, name='panda_queues_list'),
    path('panda-queues/datatable/', panda_queues_datatable_ajax, name='panda_queues_datatable_ajax'),
    path('panda-queues/json/', panda_queues_all_json, name='panda_queues_all_json'),
    # The per-queue job census: the dispatcher's pressure input
    # (monitor_app/panda/census.py); under panda/ so the external face
    # serves it.
    path('panda/queues/census/json/', panda_queue_census_json, name='panda_queue_census_json'),
    path('panda/comp/snapshot.json', comp_snapshot_json, name='comp_snapshot_json'),
    path('panda/dashboard/', prod_dashboard, name='prod_dashboard'),
    path('panda/dashboard/resources.json', task_resources_json, name='prod_dashboard_resources'),
    path('panda/dashboard/history.json', dashboard_history, {'scope': 'epicprod'},
         name='prod_dashboard_history'),
    path('panda-queues/update-from-github/', update_panda_queues_from_github, name='update_panda_queues_from_github'),
    path('panda-queues/<str:queue_name>/', panda_queue_detail, name='panda_queue_detail'),
    path('panda-queues/<str:queue_name>/json/', panda_queue_json, name='panda_queue_json'),
    
    # Rucio Endpoints
    path('rucio-endpoints/', rucio_endpoints_list, name='rucio_endpoints_list'),
    path('rucio-endpoints/datatable/', rucio_endpoints_datatable_ajax, name='rucio_endpoints_datatable_ajax'),
    path('rucio-endpoints/json/', rucio_endpoints_all_json, name='rucio_endpoints_all_json'),
    path('rucio-endpoints/update-from-github/', update_rucio_endpoints_from_github, name='update_rucio_endpoints_from_github'),
    path('rucio-endpoints/<str:endpoint_name>/', rucio_endpoint_detail, name='rucio_endpoint_detail'),
    path('rucio-endpoints/<str:endpoint_name>/json/', rucio_endpoint_json, name='rucio_endpoint_json'),
    
    # PanDA Hub
    path('panda/', panda_hub, name='panda_hub'),
    path('prod/', prod_hub, name='prod_hub'),
    path('panda/compute-efficiency/', compute_efficiency, name='compute_efficiency'),
    path('panda/compute-efficiency/data/', compute_efficiency_data, name='compute_efficiency_data'),
    path('compute-usage/', compute_usage, name='compute_usage'),
    path('compute-usage/data/', compute_usage_data,
         name='compute_usage_data'),
    path('ai/assessments/', ai_content_list, name='ai_content_list'),
    path('ai/assessments/legacy/<int:content_id>/', ai_content_legacy_detail,
         name='ai_content_legacy_detail'),
    path('ai/assessments/legacy/<int:content_id>/body/',
         ai_content_legacy_body, name='ai_content_legacy_body'),
    path('ai/assessments/<uuid:page_group_id>/', ai_content_detail,
         name='ai_content_detail'),
    path('ai/assessments/<uuid:page_group_id>/body/', ai_content_body,
         name='ai_content_body'),
    path('ai/assessments/<int:content_id>/quality/', ai_content_set_quality, name='ai_content_set_quality'),
    path('ai/assessments/<str:campaign>/<str:kind>/<str:date>/',
         ai_content_by_name, name='ai_content_by_name'),
    path('testbed/', testbed_hub, name='testbed_hub'),

    # PanDA Production Monitor
    path('panda/activity/', panda_activity, name='panda_activity'),
    # The pressure front: what production does with the ready tasks PCS
    # delivers (swf-epicprod docs/CONTINUOUS_PRODUCTION.md); the view is
    # the production domain's, mounted here under the PanDA activity tree.
    path('panda/front/', panda_front, name='panda_front'),
    # The node guard: black hole nodes judged from the job record
    # (site-canary docs/NODE_GUARD.md).
    path('panda/node-guard/', panda_node_guard, name='panda_node_guard'),
    # The storage doors production writes through, used hourly
    path('panda/storage-doors/', panda_storage_doors, name='panda_storage_doors'),
    # Remove datasets from a disk RSE where tape holds a complete copy
    path('panda/storage-doors/<str:rse>/remove/', panda_rse_deletion,
         name='panda_rse_deletion'),
    path('panda/node-guard/json/', panda_node_guard_json, name='panda_node_guard_json'),
    path('panda/node-guard/set/', panda_node_guard_set, name='panda_node_guard_set'),
    path('panda/jobs/', panda_jobs_list, name='panda_jobs_list'),
    path('panda/jobs/datatable/', panda_jobs_datatable_ajax, name='panda_jobs_datatable_ajax'),
    path('panda/jobs/filter-counts/', panda_jobs_filter_counts, name='panda_jobs_filter_counts'),
    path('panda/jobs/<int:pandaid>/', panda_job_detail, name='panda_job_detail'),
    path('panda/jobs/<int:pandaid>/payload-log/', panda_payload_log, name='panda_payload_log'),
    path('panda/jobs/<int:pandaid>/payload-report/', panda_payload_report, name='panda_payload_report'),
    path('panda/jobs/<int:pandaid>/batch-record/', panda_batch_record, name='panda_batch_record'),
    path('panda/jobs/<int:pandaid>/harvester-stdout/', panda_harvester_stdout, name='panda_harvester_stdout'),
    path('panda/allocations/<str:harvesterid>/<int:workerid>/', panda_allocation_detail, name='panda_allocation_detail'),
    path('epicprod/jobs/<int:pandaid>/', panda_job_detail, name='epicprod_job_detail'),
    path('epicprod/jobs/<int:pandaid>/refresh/', epicprod_job_refresh, name='epicprod_job_refresh'),
    path('panda/view-text/', panda_view_text, name='panda_view_text'),
    path('panda/tasks/', panda_tasks_list, name='panda_tasks_list'),
    path('panda/tasks/datatable/', panda_tasks_datatable_ajax, name='panda_tasks_datatable_ajax'),
    path('panda/tasks/filter-counts/', panda_tasks_filter_counts, name='panda_tasks_filter_counts'),
    path('panda/tasks/<int:jeditaskid>/', panda_task_detail, name='panda_task_detail'),
    path('panda/errors/', panda_errors_list, name='panda_errors_list'),
    path('panda/errors/datatable/', panda_errors_datatable_ajax, name='panda_errors_datatable_ajax'),
    path('panda/segfaults/', panda_segfaults, name='panda_segfaults'),
    path('panda/segfaults/findings/', panda_segfault_findings, name='panda_segfault_findings'),
    path('panda/segfaults/reproductions/', panda_segfault_reproductions, name='panda_segfault_reproductions'),
    path('panda/segfaults/delegated/', panda_segfault_delegated, name='panda_segfault_delegated'),
    path('panda/segfaults/findings/<str:name>/delegate/', panda_segfault_delegate,
         name='panda_segfault_delegate'),
    path('panda/segfaults/findings/<str:name>/delegations/<str:delegation_id>/reply/',
         panda_segfault_delegation_reply, name='panda_segfault_delegation_reply'),
    path('panda/segfaults/<str:key>/', panda_segfault_detail, name='panda_segfault_detail'),
    path('panda/segfaults/<str:key>/dig/', panda_segfault_dig, name='panda_segfault_dig'),
    path('panda/segfaults/<str:key>/reproduce/', panda_segfault_reproduce, name='panda_segfault_reproduce'),
    path('panda/segfaults/<str:key>/package/', panda_segfault_package, name='panda_segfault_package'),
    path('panda/segfaults/<str:key>/diagnose/', panda_segfault_diagnose, name='panda_segfault_diagnose'),
    path('panda/diagnostics/', panda_diagnostics_list, name='panda_diagnostics_list'),
    path('panda/diagnostics/datatable/', panda_diagnostics_datatable_ajax, name='panda_diagnostics_datatable_ajax'),
    path('panda/node-declines/', panda_node_declines, name='panda_node_declines'),
    path('panda/worker-starts/', worker_admission, name='worker_admission'),
    path('api/osg-image-demand/', osg_image_demand, name='osg_image_demand'),
    path('panda/epic-queues/', epic_queues_list, name='epic_queues_list'),
    path('panda/epic-queues/<str:queue_name>/', epic_queue_detail, name='epic_queue_detail'),
    path('panda/epic-queues/<str:queue_name>/description/', epic_queue_description_update,
         name='epic_queue_description_update'),

    # Alarms
    path('alarms/', alarm_views.alarms_dashboard, name='alarms_dashboard'),
    path('alarms/events/<str:event_uuid>/', alarm_views.alarm_event_detail,
         name='alarm_event_detail'),
    path('alarms/runs/<str:run_uuid>/<str:entry_id>/',
         alarm_views.alarm_run_report, name='alarm_run_report'),
    path('alarms/<str:entry_id>/task/',
         alarm_views.alarm_task_history, name='alarm_task_history'),
    path('alarms/pings/create/', alarm_views.ping_create, name='ping_create'),
    path('alarms/pings/<str:ping_uuid>/fulfil/', alarm_views.ping_fulfil,
         name='ping_fulfil'),
    path('alarms/teams/new/', alarm_views.team_new, name='team_new'),
    path('alarms/teams/create/', alarm_views.team_create, name='team_create'),
    path('alarms/teams/<str:at_name>/edit/', alarm_views.team_edit, name='team_edit'),
    path('alarms/teams/<str:at_name>/save/', alarm_views.team_save, name='team_save'),
    path('alarms/teams/<str:at_name>/versions/<int:version_num>/',
         alarm_views.team_version, name='team_version'),
    path('alarms/<str:entry_id>/edit/', alarm_views.alarm_config_edit,
         name='alarm_config_edit'),
    path('alarms/<str:entry_id>/save/', alarm_views.alarm_config_save,
         name='alarm_config_save'),
    path('alarms/<str:entry_id>/versions/<int:version_num>/',
         alarm_views.alarm_config_version, name='alarm_config_version'),
    path('alarms/<str:entry_id>/test/', alarm_views.alarm_test, name='alarm_test'),

    # PanDA Database
    path('panda-database/', panda_database_tables_list, name='panda_database_tables_list'),
    path('panda-database/datatable/', panda_database_tables_datatable_ajax, name='panda_database_tables_datatable_ajax'),
    path('panda-database/<str:table_name>/', panda_database_table_list, name='panda_database_table_list'),
    path('panda-database/<str:table_name>/datatable/', panda_database_table_datatable_ajax, name='panda_database_table_datatable_ajax'),
    path('panda-database/<str:table_name>/<str:row_id>/', panda_database_table_row_detail, name='panda_database_table_row_detail'),
    
    # iDDS Database
    path('idds-database/', idds_database_tables_list, name='idds_database_tables_list'),
    path('idds-database/datatable/', idds_database_tables_datatable_ajax, name='idds_database_tables_datatable_ajax'),
    path('idds-database/<str:table_name>/', idds_database_table_list, name='idds_database_table_list'),
    path('idds-database/<str:table_name>/datatable/', idds_database_table_datatable_ajax, name='idds_database_table_datatable_ajax'),
    
    # API
    path('api/', include('monitor_app.api_urls')),
]
