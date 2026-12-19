"""Physics selection, history and filters without a production database."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.http import QueryDict

from monitor_app.inclusive_filter import InclusiveFilter
from monitor_app.physics_live import FACETS, _lines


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
        assert InclusiveFilter(QueryDict('f=group:ana%40')).apply(rows, FACETS) == rows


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
    keep = InclusiveFilter(QueryDict('f=recommendation:keep'))
    assert [r['id'] for r in keep.apply(rows, FACETS)] == [2]
    assert rows[1]['plan'].endswith('#pc-pc1')
