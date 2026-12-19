"""Physics activity from the epicprod action stream (docs/ACTION_STREAM.md)."""
from datetime import timedelta

from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from pcs import plan_records
from pcs.models import ProdRequest, ProdTask
from pcs.plan_conveners import CONVENER_GROUPS
from pcs.services import request_pwgs

from .epicprod_logging import EPICPROD_APP_NAME
from .inclusive_filter import Facet, InclusiveFilter
from .live_curated import MAX_WINDOW_H, WINDOW_H, _people, _who
from .log_links import subject_href
from .models import AppLog


REQUESTS = {
    'prodrequest_compose': 'Request',
    'prod_request_convener_review': 'Request review',
    'prod_request_priority_set': 'Priority',
}
PLANS = {
    'campaign_plan_convener_set': 'Recommendation',
    'campaign_plan_set': 'Plan decision',
}
ACTIONS = {
    **REQUESTS, **PLANS,
    'campaign_instancing': 'Campaign',
    'evgen_task_submit': 'Submission',
    'rucio_arrivals': 'New files',
    'validation_result_received': 'Validation',
}
GROUP_CODES = {name: code for code, name in CONVENER_GROUPS.items()}
FACETS = [
    Facet('recommendation', 'Recommendation', lambda r: r.get('recommendation'),
          display=str.capitalize, order=['keep', 'defer', 'retire', 'cleared']),
    Facet('group', 'Group or requestor', lambda r: r.get('groups')),
    Facet('campaign', 'Campaign', lambda r: r.get('campaign')),
    Facet('activity', 'Activity', lambda r: r['activity']),
]


def _request_line(extra, req):
    """The decision belongs to the log. PCS supplies the sample description."""
    action = extra['action']
    detail = []
    if action == 'prod_request_convener_review':
        detail.append(str(extra.get('verdict') or 'Reviewed').capitalize())
    elif action == 'prod_request_priority_set':
        priority = extra.get('priority')
        detail.append(f'Priority {priority}' if priority is not None else 'Priority cleared')
    names = []
    if req:
        names = request_pwgs(req)
        fields = (req.data or {}).get('filters') or {}
        sample = ' '.join(str(fields[k]) for k in
                          ('process', 'species', 'beam', 'q2', 'sample') if fields.get(k))
        registered = (req.data or {}).get('registered_sample') or {}
        detail.extend([sample or registered.get('did'), req.gen_config or fields.get('generator'),
                       f'{req.nevents:,} events' if req.nevents else ''])
    # Keep the @ to distinguish email requestors from group names.
    requestor = extra.get('requestor') or (req.requestor if req else '')
    contacts = [s.strip() for s in requestor.split(';') if s.strip()]
    if names:
        contacts = [s for s in contacts if '@' in s]
    groups = []
    for name in names + contacts:
        local, marker, _ = name.partition('@')
        label = GROUP_CODES.get(name, local + marker)
        if label not in groups:
            groups.append(label)
    return dict(label=f"Request {extra['subject_key']}", groups=groups,
                detail=' · '.join(filter(None, detail)))


def _plan_lines(record, seen):
    """Use the same save matching, history and links as the individual log page."""
    extra = record['extra_data']
    campaign = extra['subject_key']
    group = extra.get('group')
    table = plan_records.changed_rows(extra, record['timestamp'])
    base = dict(campaign=campaign, groups=[group] if group else [])
    if not table or table['note']:
        yield dict(base, label='Plan update', detail=table['note'] if table else record['message'])
    if not table:
        return
    for cells in table['rows']:
        fields = {key: cell['text'] for key, cell in zip(table['columns'], cells)}
        pc = fields['Configuration']
        choice = fields.get('Recommendation')
        if choice:
            key = (campaign, group, pc)
            if key in seen:
                continue
            seen.add(key)
        size = fields.get('Events')
        yield dict(base, label=pc, href=cells[0]['href'], plan=cells[-1]['href'],
                   recommendation=choice, disposition=fields.get('Disposition'),
                   detail=' · '.join(filter(None, (fields.get('What it is'),
                                                     f'{size} events' if size else '',
                                                     fields.get('Comment')))))


def _arrivals(extra):
    """An arrival sweep can cover several campaigns and samples."""
    if not extra.get('total_files'):
        return
    if not extra.get('campaign_details'):
        yield dict(label='JLab Rucio', detail=extra.get('summary') or f"{extra['total_files']:,} files")
    for campaign, data in (extra.get('campaign_details') or {}).items():
        for location, count in sorted(data['locations'].items()):
            yield dict(campaign=campaign, label=f'{count:,} files', detail=location,
                       href=subject_href('campaign', campaign))


def _lines(records, requests, tasks):
    seen = set()
    for record in records:  # newest first, including clears
        extra = record['extra_data']
        action = extra['action']
        key = str(extra.get('subject_key') or '')
        if action in PLANS:
            parts = _plan_lines(record, seen)
        elif action == 'rucio_arrivals':
            parts = _arrivals(extra)
        elif action in REQUESTS:
            if extra.get('changed') is False:
                continue
            parts = [_request_line(extra, requests.get(key))]
        elif action == 'campaign_instancing':
            if not extra.get('minted_editions'):
                continue
            parts = [dict(campaign=key, label=extra.get('release') or key,
                          detail=f"New editions: {extra['minted_editions']}")]
        else:
            task = tasks.get(key)
            pc = task.dataset.physics_config if task else None
            detail = (extra.get('status') if action == 'validation_result_received'
                      else f"PanDA task {extra.get('jedi_task_id', '')}")
            parts = [dict(label=key, href=reverse('pcs:prod_task_detail', args=[key]),
                          campaign=task.campaign.name if task and task.campaign else '',
                          groups=pc.requestors if pc else [],
                          detail=f'{detail} · {pc.summary}' if pc else detail)]
        for part in parts:
            if 'href' not in part:
                part['href'] = subject_href(extra.get('subject_type'), key)
            yield dict(part, id=record['id'], at=record['timestamp'],
                       activity=ACTIONS[action], username=extra.get('username'))


def physics_live(request):
    try:
        hours = max(1, min(MAX_WINDOW_H, int(request.GET.get('hours', WINDOW_H))))
    except ValueError:
        hours = WINDOW_H
    since = timezone.now() - timedelta(hours=hours)
    # A request review or a delivery can be quiet on the operations channel.
    records = list(AppLog.objects.filter(
        app_name=EPICPROD_APP_NAME, timestamp__gte=since,
        extra_data__outcome='ok', extra_data__action__in=list(ACTIONS),
    ).order_by('-timestamp', '-id').values('id', 'timestamp', 'message', 'extra_data'))
    ids = {r['extra_data'].get('subject_key') for r in records
           if r['extra_data']['action'] in REQUESTS}
    requests = {str(r.pk): r for r in ProdRequest.objects.filter(
        pk__in=[k for k in ids if str(k).isdigit()])}
    names = {r['extra_data']['subject_key'] for r in records
             if r['extra_data']['action'] in ('evgen_task_submit', 'validation_result_received')}
    tasks = {t.composed_name: t for t in ProdTask.objects.filter(
        dataset__composed_name__in=names).select_related(
            'campaign', 'dataset__physics_config__physics_tag',
            'dataset__physics_config__background_tag')}
    people = _people(records)
    lines = list(_lines(records, requests, tasks))
    for line in lines:
        line['who'] = _who(line['username'], people)
    flt = InclusiveFilter(request.GET, noun='updates')
    flt.annotate(lines, FACETS)
    return render(request, 'monitor_app/physics_live.html', {
        'hours': hours, 'since': since, 'lines': lines,
        'inclusive_filter': flt.context(lines, FACETS, request, pin=True),
    })
