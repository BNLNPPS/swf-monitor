"""Where what a log record names can be read: the page of a record's subject
and of the tasks, jobs, queues and records its fields carry
(ACTION_STREAM.md, The record page). A name with no page of its own gets no
link."""
from django.urls import NoReverseMatch, get_script_prefix, reverse
from django.utils.http import urlencode

LOG = 'log'
TASK = 'panda_task'
JOB = 'panda_job'
QUEUE = 'panda_queue'

# subject type -> (route, URL argument, query, fragment); one of the last
# three carries the subject's key.
_SUBJECTS = {
    'campaign': ('pcs:pcs_campaign_plan', None, 'campaign', ''),
    'campaign_task': ('pcs:prod_task_compose', None, 'selected', ''),
    'prod_task': ('pcs:prod_task_compose', None, 'selected', ''),
    'pcs_task': ('pcs:prod_task_compose', None, 'selected', ''),
    'task': ('pcs:prod_task_compose', None, 'selected', ''),
    'dataset': ('pcs:datasets_compose', None, 'selected', ''),
    'physics_config': ('pcs:pcs_config_detail', 'label', '', ''),
    'prod_request': ('pcs:pcs_requests_list', None, '', 'req-'),
    'crash_signature': ('monitor_app:panda_segfault_detail', 'key', '', ''),
    'workflow_execution': ('monitor_app:workflow_execution_detail', 'execution_id', '', ''),
    'run': ('monitor_app:run_detail', 'run_number', '', ''),
    TASK: ('monitor_app:panda_task_detail', 'jeditaskid', '', ''),
    JOB: ('monitor_app:panda_job_detail', 'pandaid', '', ''),
    QUEUE: ('monitor_app:epic_queue_detail', 'queue_name', '', ''),
    LOG: ('monitor_app:log_detail', 'log_id', '', ''),
}
_SUBJECTS['queue'] = _SUBJECTS[QUEUE]

# The fields that name something with a page, by what they name.
FIELDS = {
    'execution_id': 'workflow_execution', 'run_id': 'run',
    'jeditaskid': TASK, 'jedi_task_id': TASK, 'jedi_task_ids': TASK,
    'task_ids': TASK, 'queue_tasks': TASK, 'active_tasks': TASK,
    'pandaid': JOB, 'record_id': LOG, 'cleared_ids': LOG,
    'queue': QUEUE, 'site': QUEUE, 'previous_site': QUEUE,
    'recommended': QUEUE, 'from': QUEUE, 'to': QUEUE,
    'task_name': 'campaign_task', 'source_task': 'campaign_task',
}
_NUMBERED = frozenset({TASK, JOB, LOG})


def subject_href(subject_type, key):
    """The page of one named thing, or '' when it has none."""
    key = '' if key is None or isinstance(key, bool) else str(key)
    target = _SUBJECTS.get(subject_type)
    if not target or not key or (subject_type in _NUMBERED and not key.isdigit()):
        return ''
    if subject_type in (QUEUE, 'queue') and not _known_queue(key):
        return ''
    route, argument, query, fragment = target
    try:
        href = reverse(route, kwargs={argument: key} if argument else None)
    except NoReverseMatch:
        return ''  # a key its page's address cannot carry
    if query:
        return f'{href}?{urlencode({query: key})}'
    return f'{href}#{fragment}{key}' if fragment else href


def field_href(field, value):
    """The page of what a record's field names, or ''."""
    if field == 'url':
        return recorded_href(value)
    return subject_href(FIELDS[field], value) if field in FIELDS else ''


def recorded_href(url):
    """A recorded page address as a link from here: a path is taken under
    this deployment's prefix, with or without it as recorded."""
    url = str(url or '')
    if url.startswith(('https://', 'http://')):
        return url
    if not url.startswith('/') or url.startswith('//'):
        return ''
    prefix = get_script_prefix()
    if prefix != '/' and url.startswith(prefix):
        return url
    if url.startswith('/prod/'):
        url = url[len('/prod'):]
    return prefix.rstrip('/') + url


def _known_queue(name):
    from .models import PandaQueue
    return PandaQueue.objects.filter(queue_name=name).exists()
