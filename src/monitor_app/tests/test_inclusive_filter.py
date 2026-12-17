"""The inclusive filter's rule, counts, chips and URLs (no database)."""
from django.http import QueryDict

from monitor_app.inclusive_filter import Facet, InclusiveFilter, View


class Req:
    path = '/pcs/plan/'

    def __init__(self, query=''):
        self.GET = QueryDict(query)


ROWS = [
    {'pc': 'a', 'groups': ['INCLUSIVE'], 'beam': '18x275', 'process': 'DIS'},
    {'pc': 'b', 'groups': ['INCLUSIVE', 'EDT'], 'beam': '10x100', 'process': 'DIS'},
    {'pc': 'c', 'groups': ['EDT'], 'beam': '18x275', 'process': 'DVCS'},
    {'pc': 'd', 'groups': ['TRACKING'], 'beam': '', 'process': 'SINGLE'},
    {'pc': 'e', 'groups': ['EDT'], 'beam': '5x41', 'process': 'DVCS'},
]
FACETS = [Facet('requestor', 'Requestor', lambda r: r['groups']),
          Facet('beam', 'Beam', lambda r: r['beam']),
          Facet('process', 'Process', lambda r: r['process'])]


def shown(query, **kw):
    req = Req(query)
    flt = InclusiveFilter(req.GET, **kw)
    return ''.join(r['pc'] for r in flt.apply(ROWS, FACETS))


def counts(query, key, **kw):
    req = Req(query)
    flt = InclusiveFilter(req.GET, **kw)
    rows = dict((f['key'], f) for _label, f in flt.facet_rows(ROWS, FACETS, req))
    return {i['raw']: i['count'] for i in rows[key]['items']}


def test_nothing_selected_shows_every_row():
    assert shown('') == 'abcde'


def test_values_of_one_facet_are_alternatives():
    assert shown('f=requestor:INCLUSIVE|requestor:EDT') == 'abce'


def test_facets_narrow_each_other():
    assert shown('f=requestor:INCLUSIVE|requestor:EDT|beam:18x275') == 'ac'
    assert shown('f=beam:18x275|process:DIS') == 'a'


def test_every_rule_for_a_page_that_fixes_it():
    assert shown('f=requestor:INCLUSIVE|requestor:EDT', match='all') == 'b'


def test_match_parameter_in_the_url_is_not_read():
    assert shown('f=requestor:INCLUSIVE|requestor:EDT&match=all') == 'abce'


def test_frame_must_hold_and_selection_narrows_within_it():
    assert shown('n=process:DVCS') == 'ce'
    assert shown('n=process:DVCS&f=beam:18x275|beam:10x100') == 'c'


def test_legacy_parameter_is_read_into_the_frame():
    assert shown('process=DVCS', legacy={'process': 'process'}) == 'ce'


def test_no_row_meets_a_selection_on_a_facet_the_page_lacks():
    assert shown('f=nosuch:x') == ''
    assert shown('f=nosuch:x|beam:5x41') == ''
    assert shown('n=nosuch:x') == ''
    assert counts('f=nosuch:x', 'beam') == {'10x100': 0, '18x275': 0, '5x41': 0}


def test_counts_say_what_a_tick_leads_to():
    # Beam 18x275 ticked: the Requestor counts are within that beam, the
    # Beam counts stay those of the other facets' selection (none).
    assert counts('f=beam:18x275', 'requestor') == {'EDT': 1, 'INCLUSIVE': 1, 'TRACKING': 0}
    assert counts('f=beam:18x275', 'beam') == {'10x100': 1, '18x275': 2, '5x41': 1}
    assert counts('f=beam:18x275|requestor:EDT', 'process') == {'DIS': 0, 'DVCS': 1, 'SINGLE': 0}
    assert counts('f=beam:18x275|requestor:EDT', 'beam') == {'10x100': 1, '18x275': 1, '5x41': 1}


def test_counts_under_the_every_rule_are_within_the_shown_rows():
    assert counts('f=requestor:EDT', 'requestor', match='all') == {'EDT': 3, 'INCLUSIVE': 1, 'TRACKING': 0}


def test_ticked_value_no_row_carries_stays_listed():
    assert counts('f=beam:1x1', 'beam')['1x1'] == 0


def test_frame_and_view_values_no_row_carries_are_listed():
    assert counts('n=beam:1x1', 'beam')['1x1'] == 0
    req = Req()
    ctx = InclusiveFilter(req.GET).context(
        ROWS, FACETS, req, views=[View('Gone', [('beam', '2x2')])])
    beam = dict(ctx['facet_rows'])['Beam']
    assert [i['count'] for i in beam['items'] if i['raw'] == '2x2'] == [0]


def test_clear_drops_the_search_too():
    req = Req('campaign=26.07&q=dis&n=process:DVCS&f=beam:18x275')
    flt = InclusiveFilter(req.GET)
    assert flt.clear_url(req) == '/pcs/plan/?campaign=26.07'
    assert 'q=dis' in flt.toggle_url(req, 'beam', '5x41')


def test_echo_and_urls_carry_no_match():
    req = Req('f=beam:18x275&match=all&campaign=26.07')
    flt = InclusiveFilter(req.GET)
    assert flt.echo == {'f': 'beam:18x275'}
    url = flt.toggle_url(req, 'process', 'DIS')
    assert 'match' not in url and 'campaign=26.07' in url
    assert 'f=beam%3A18x275%7Cprocess%3ADIS' in url
    assert flt.toggle_url(req, 'beam', '18x275') == '/pcs/plan/?campaign=26.07'


def test_chips_drop_one_filter_each():
    req = Req('n=process:DVCS&f=beam:18x275|requestor:EDT')
    flt = InclusiveFilter(req.GET)
    chips = flt.chips(FACETS, req)
    assert [(c['label'], c['value'], c['frame']) for c in chips] == [
        ('Process', 'DVCS', True), ('Beam', '18x275', False), ('Requestor', 'EDT', False)]
    assert 'n=' not in chips[0]['url'] and 'beam%3A18x275%7Crequestor%3AEDT' in chips[0]['url']
    assert 'n=process%3ADVCS' in chips[1]['url'] and 'f=requestor%3AEDT' in chips[1]['url']


def test_context_counts_views_and_pin():
    req = Req('f=process:DVCS')
    flt = InclusiveFilter(req.GET, noun='configurations')
    view = View('DVCS rows', [('process', 'DVCS')], title='t')
    other = View('At 18x275', [('beam', '18x275')])
    ctx = flt.context(ROWS, FACETS, req, pin=True, views=[view, other])
    assert (ctx['shown'], ctx['total'], ctx['pin'], ctx['every']) == (2, 5, True, False)
    assert [v['active'] for v in ctx['views']] == [True, False]
    assert ctx['views'][0]['url'] == '/pcs/plan/'            # in force: a click clears it
    assert ctx['views'][1]['url'] == '/pcs/plan/?f=beam%3A18x275'
    assert 'match' not in ctx
    plain = flt.context(ROWS, FACETS, req)
    assert plain['pin'] is False and plain['views'] == []
