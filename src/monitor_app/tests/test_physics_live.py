"""Physics selection, history and filters without a production database."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.http import QueryDict

from monitor_app.narrowing_filter import NarrowingFilter
from monitor_app.physics_live import FACETS, _lines, day_rows


def record(pk, action, **extra):
    return dict(id=pk, timestamp=datetime.now(timezone.utc), message=action,
                extra_data=dict(action=action, outcome='ok', live_default=False, **extra))


def test_quiet_reviews_and_deliveries_but_no_empty_sweep():
    request = SimpleNamespace(requestor='Inclusive', gen_config='BeAGLE', nevents=5000000,
                              data={'filters': {'species': 'eHe3', 'beam': '9x166'}})
    rows = list(_lines([
        record(3, 'rucio_arrivals', total_files=0),
        record(2, 'rucio_arrivals', total_files=12,
               campaign_details={'26.12': {'locations': {'a': 4, 'b': 8}}}),
        record(1, 'prod_request_convener_review', subject_type='prod_request',
               subject_key='880', verdict='approved'),
    ], {'880': request}, {}))
    assert [r['label'] for r in rows] == ['4 files', '8 files', 'Request 880']
    assert rows[-1]['groups'] == ['INCLUSIVE']
    assert rows[-1]['href'].endswith('#req-880')
    assert 'Approved · eHe3 9x166' in rows[-1]['detail']


def test_requestor_login_remains_filterable_alongside_working_groups():
    req = SimpleNamespace(requestor='ana@example.org', gen_config='', nevents=None,
                          data={'pwgs': ['Inclusive']})
    record1 = record(1, 'prodrequest_compose', subject_type='prod_request', subject_key='1')
    for data, expected in [(req.data, ['INCLUSIVE', 'ana@']), ({}, ['ana@'])]:
        req.data = data
        rows = list(_lines([record1], {'1': req}, {}))
        assert rows[0]['groups'] == expected
        assert NarrowingFilter(QueryDict('group=ana%40')).apply(rows, FACETS) == rows


def test_filter_uses_latest_choice_per_group_including_clears():
    def save(pk, group, choice):
        return record(pk, 'campaign_plan_convener_set', subject_key='26.12',
                      group=group, username='convener', choice=choice)

    def changes(extra, at):
        return dict(columns=['Configuration', 'Recommendation', ''], note='',
                    rows=[[dict(text='pc1', href='/pc1'), dict(text=extra['choice']),
                           dict(text='Plan row', href='/plan/#pc-pc1')]])

    with patch('monitor_app.physics_live.plan_records.changed_rows', side_effect=changes):
        rows = list(_lines([save(3, 'EDT', 'cleared'), save(2, 'INCLUSIVE', 'keep'),
                            save(1, 'EDT', 'keep')], {}, {}))
    assert [r['id'] for r in rows] == [3, 2]
    keep = NarrowingFilter(QueryDict('recommendation=keep'))
    assert [r['id'] for r in keep.apply(rows, FACETS)] == [2]
    assert rows[1]['plan'].endswith('#pc-pc1')


def test_bookmarked_week_keeps_all_choices_and_the_window():
    req = SimpleNamespace(path='/logs/physics-live/')
    rows = [dict(activity='Recommendation', groups=[g], recommendation=c)
            for g, c in [('EDT', 'defer'), ('INCLUSIVE', 'keep')]]
    flt = NarrowingFilter(QueryDict('hours=168&group=EDT'), FACETS, preserve=('hours',))
    context = flt.context(rows, FACETS, req)
    bar = context['bars'][0]
    assert [(i['value'], i['count']) for i in bar['items']] == [('keep', 0), ('defer', 1)]
    assert 'hours=168' in bar['items'][1]['url']
    assert context['clear_url'] == '/logs/physics-live/?hours=168'


def test_dashboard_rows_count_a_day_by_group_and_link_each_count():
    late = datetime(2026, 12, 18, 23, 12, tzinfo=timezone.utc)   # 18:12 ET
    next_day_utc = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)  # 12/17 21:00 ET
    keep = dict(activity='Recommendation', groups=['EDT'], campaign='26.12', recommendation='keep')
    rows = day_rows([
        dict(keep, at=late, recommendation='retire'), dict(keep, at=late), dict(keep, at=late),
        dict(activity='Request', groups=[], at=next_day_utc),
        dict(activity='Priority', groups=[], at=next_day_utc),
        dict(activity='Priority', groups=[], at=next_day_utc),
        dict(activity='Plan decision', campaign='26.12', disposition='include', at=next_day_utc),
    ], lambda select: '?' + '&'.join(f'{k}={v}' for k, v in select.items()))
    assert [r['detail'] for r in rows] == [
        'EDT on 26.12, 12/18: 2 keep, 1 retire; last at 18:12 ET',
        'Requests, 12/17: 1 new, 2 priorities set; last at 21:00 ET',
        '26.12 plan, 12/17: 1 include; last at 21:00 ET']
    assert rows[0]['parts'][1]['link'] == (
        '?day=2026-12-18&activity=Recommendation&campaign=26.12&group=EDT&recommendation=retire')
    assert rows[1]['parts'][1]['link'] == '?day=2026-12-17&activity=Priority'
    assert rows[2]['parts'][0]['choice'] == 'keep'
