"""Physics activity from the epicprod action stream (docs/ACTION_STREAM.md)."""
from collections import Counter
from datetime import date, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from pcs import plan_records
from pcs.models import ProdRequest, ProdTask
from pcs.plan_conveners import CONVENER_GROUPS
from pcs.services import request_pwgs
from pcs.working_groups import short_requestor

from .epicprod_logging import EPICPROD_APP_NAME
from .narrowing_filter import Facet, NarrowingFilter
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
# The dashboard's panel (docs/PROD_DASHBOARD.md): its Data arrivals and Tasks
# in flight panels already show new files and submissions.
PANEL_ACTIONS = [a for a in ACTIONS if a not in ('rucio_arrivals', 'evgen_task_submit')]
PANEL_LINES = 8
CHOICES = ['include', 'keep', 'defer', 'retire', 'cleared']
ET = ZoneInfo('America/New_York')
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
    requestor = extra.get('requestor') or (req.requestor if req else '')
    contacts = [s.strip() for s in requestor.split(';') if s.strip()]
    if names:
        contacts = [s for s in contacts if '@' in s]
    groups = list(dict.fromkeys(short_requestor(GROUP_CODES.get(name, name))
                                for name in names + contacts))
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
                          count=extra['minted_editions'],
                          detail=f"New editions: {extra['minted_editions']}")]
        else:
            task = tasks.get(key)
            pc = task.dataset.physics_config if task else None
            detail = (extra.get('status') if action == 'validation_result_received'
                      else f"PanDA task {extra.get('jedi_task_id', '')}")
            parts = [dict(label=key, href=reverse('pcs:prod_task_detail', args=[key]),
                          campaign=task.campaign.name if task and task.campaign else '',
                          groups=[short_requestor(g) for g in pc.requestors] if pc else [],
                          detail=f'{detail} · {pc.summary}' if pc else detail)]
        for part in parts:
            if 'href' not in part:
                part['href'] = subject_href(extra.get('subject_type'), key)
            yield dict(part, id=record['id'], at=record['timestamp'],
                       activity=ACTIONS[action], username=extra.get('username'))


def activity_since(since, actions=ACTIONS):
    """The successful physics records since ``since``, newest first, and
    their lines, for the page and the dashboard's panel."""
    # A request review or a delivery can be quiet on the operations channel.
    records = list(AppLog.objects.filter(
        app_name=EPICPROD_APP_NAME, timestamp__gte=since,
        extra_data__outcome='ok', extra_data__action__in=list(actions),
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
    return records, list(_lines(records, requests, tasks))


def _panel_place(line):
    """Where a line counts on the panel: the row's label, the page's
    selection for the row, what is counted, and the selection for that."""
    activity, campaign = line['activity'], line.get('campaign') or ''
    if activity in REQUESTS.values():
        what = {'Request': 'new', 'Request review': 'reviewed', 'Priority': 'priority set'}[activity]
        return 'Requests', {'q': 'Request'}, what, {'activity': activity}
    select = {'activity': activity, **({'campaign': campaign} if campaign else {})}
    if activity == 'Recommendation':
        group = (line.get('groups') or [''])[0]
        if group:
            select['group'] = group
        choice = line.get('recommendation')
        return (f"{group or 'Conveners'} on {campaign}", select, choice or 'plan update',
                {**select, **({'recommendation': choice} if choice else {})})
    if activity == 'Plan decision':
        choice = line.get('disposition')
        return (f'{campaign} plan', select, choice or 'plan update',
                {**select, **({'q': choice} if choice else {})})
    if activity == 'Campaign':
        return f'{campaign} campaign', select, 'new edition', select
    return activity, {'activity': activity}, line['detail'].split(' · ')[0] or 'received', select


def day_rows(lines, link):
    """The lines counted by ET day and by group or kind of activity,
    newest first. ``link`` makes a page URL from a selection, which here
    always names the day."""
    rows = {}
    for line in lines:
        at = line['at'].astimezone(ET)
        label, select, what, part = _panel_place(line)
        day = {'day': at.date().isoformat()}
        row = rows.setdefault((at.date(), label), {
            'at': at.isoformat(), 'day': f'{at:%m/%d}', 'label': label, 'link': link({**day, **select}),
            'counts': Counter(), 'links': {}})
        row['counts'][what] += line.get('count') or 1
        row['links'].setdefault(what, link({**day, **part}))
    for row in rows.values():
        counts, links = row.pop('counts'), row.pop('links')
        rank = {c: i for i, c in enumerate(CHOICES + ['new', 'reviewed', 'priority set'])}
        row['parts'] = [{'count': counts[w], 'text': _plural(w, counts[w]), 'link': links[w],
                         'choice': 'keep' if w == 'include' else w if w in CHOICES else ''}
                        for w in sorted(counts, key=lambda w: rank.get(w, len(rank)))]
        said = ', '.join(f"{p['count']:,} {p['text']}" for p in row['parts'])
        row['detail'] = f"{row['label']}, {row['day']}: {said}; last at {row['at'][11:16]} ET"
    return list(rows.values())


def _plural(what, count):
    several = {'priority set': 'priorities set', 'new edition': 'new editions',
               'plan update': 'plan updates'}
    return several.get(what, what) if count != 1 else what


def panel(now, site):
    """The dashboard's physics-live panel: the last week's activity, a row
    for each day and group or kind (docs/COMP_SNAPSHOT.md, Physics)."""
    def link(select):
        return f"{site}/logs/physics-live/?{urlencode({'hours': MAX_WINDOW_H, **select})}"
    lines = activity_since(now - timedelta(hours=MAX_WINDOW_H), PANEL_ACTIONS)[1]
    rows = day_rows(lines, link)
    return {'window_hours': MAX_WINDOW_H, 'updates': len(lines), 'rows': len(rows),
            'link': link({}), 'items': rows[:PANEL_LINES]}


def physics_live(request):
    try:
        hours = max(1, min(MAX_WINDOW_H, int(request.GET.get('hours', WINDOW_H))))
    except ValueError:
        hours = WINDOW_H
    since = timezone.now() - timedelta(hours=hours)
    try:
        day = date.fromisoformat(request.GET.get('day', ''))
    except ValueError:
        day = None
    records, lines = activity_since(since)
    if day:  # the dashboard's counts are a day's
        lines = [line for line in lines if line['at'].astimezone(ET).date() == day]
    people = _people(records)
    for line in lines:
        line['who'] = _who(line['username'], people)
    flt = NarrowingFilter(request.GET, FACETS, preserve=('hours', 'day') if day else ('hours',))
    shown = flt.annotate(lines, FACETS)
    return render(request, 'monitor_app/physics_live.html', {
        'hours': hours, 'since': since, 'day': day, 'lines': lines,
        'shown': shown, 'narrowing_filter': flt.context(lines, FACETS, request),
    })
