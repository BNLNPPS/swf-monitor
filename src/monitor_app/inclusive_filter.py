"""Inclusive filter: a facet filter of checklists, one per column.

Each facet is a button that opens a checklist of its values with counts.
Ticked values of one facet are alternatives; facets narrow each other:
Requestor INCLUSIVE and EDT with Beam 18x275 shows the rows of either
group at that beam. Every value stays listed; its count is the number of
rows it would give with the other facets' selections in force, and a
value that would give none is greyed. The selection shows as removable
chips beside the shown count; Clear all clears everything. With nothing
selected every row is shown. A page whose rows carry several values of
one facet and whose reader wants the rows carrying every ticked value
fixes that rule with ``match='all'``.

The selection is applied in the browser. The server renders every row
once, each carrying its facet values in a ``data-if`` attribute and the
initial hidden state from the URL, and the include's script does the
rest without a request: the ticks, show and hide, the counts, the chips,
the URL. State rides one URL parameter, ``f``, the selections in click
order as ``facet:value`` pairs joined by ``|``
(``?f=process:DIS|beam:10x100``), rewritten with replaceState on each
click, so the page stays bookmarkable and a consumer that carries the
page's query forward carries the keys. A link may also frame the page
with ``n``, the same syntax, pairs a row must ALL carry (what a count on
another page means); the frame shows as chips of its own and clear all
drops it. A page that had one parameter per facet names them in
``legacy``; those are read into ``n``, so old links open exactly what
they opened before. The former ``match`` URL parameter is no longer
read or written.

Usage, on a view whose rows are plain mappings::

    facets = [Facet('process', 'Process', lambda r: r['process']), ...]
    flt = InclusiveFilter(request.GET, legacy={'process': 'process'})
    shown = flt.annotate(rows_all, facets)   # row['if_attr'], row['if_hidden']
    context['inclusive_filter'] = flt.context(rows_all, facets, request)

in the template ``{% include 'monitor_app/_inclusive_filter.html' %}``
above the table, and on every row
``<tr data-if="{{ r.if_attr }}"{% if r.if_hidden %} class="swf-if-hidden"{% endif %}>``.
An element with class ``swf-if-shown`` receives the shown count. A page
script that must follow the selection listens for the ``swf-if-change``
event on ``document`` (``detail.selections``, ``detail.query``,
``detail.shown``) and reads visible rows as ``tr[data-if]:not(.swf-if-hidden)``.
``context(..., pin=True)`` seats the count and the chips in the site's
latched header; ``views=[View(...)]`` offers named selections as one-click
buttons.
"""

import json
from urllib.parse import urlencode

PARAM = 'f'
SEP = '|'


class Facet:
    """One filter axis.

    ``values(row)`` returns the value or values the row carries in this
    facet; None or an empty iterable means none. ``display`` maps a value
    to what is shown; ``order`` fixes the listing order as a list of
    values or a sort key, else values sort.
    """

    def __init__(self, key, label, values, display=None, order=None):
        self.key = key
        self.label = label
        self._values = values
        self.display = display or (lambda v: v)
        self.order = order

    def values(self, row):
        got = self._values(row)
        if got is None or got == '':
            return ()
        if isinstance(got, (str, int, float)):
            return (str(got),)
        return tuple(str(v) for v in got if v is not None and v != '')


SEARCH_PARAM = 'q'
# The narrowing frame: selections a row must ALL carry, from links that
# name an intersection (the completion panel's cells, the former
# one-per-facet links). Clicks on the page add to f, never to n.
NARROW_PARAM = 'n'
# The former match mode's URL parameter: no longer read; dropped from
# the URLs the filter writes.
MATCH_PARAM = 'match'
MATCH_ANY = 'any'
MATCH_ALL = 'all'
# A checklist longer than this carries a find box.
FIND_FROM = 8


class View:
    """A named selection offered as a one-click button: ``pairs`` are
    (facet key, value) and replace whatever is selected; a second click
    clears them. ``title`` is the button's hover text."""

    def __init__(self, label, pairs, title=''):
        self.label = label
        self.pairs = [(str(k), str(v)) for k, v in pairs]
        self.title = title


class InclusiveFilter:
    """The selections in ``query`` (``f``): ticked values of one facet
    are alternatives and facets narrow each other; a narrowing frame
    (``n``: every pair must hold); and a free-text search (``q``),
    applied in the browser over each row. A row shows when it carries
    every narrowing pair, carries a ticked value of every facet that has
    one, and contains the search text. A page's former one-per-facet
    parameters are read into the frame. ``noun`` names what a row is on
    the page ("configurations"), for the text the include shows.
    ``match='all'`` fixes the other rule for a page whose rows carry
    several values of a facet: a row shows only when it carries every
    ticked value. ``match='any'`` is accepted and means the default."""

    def __init__(self, query, param=PARAM, legacy=None, noun='rows', match=None):
        self.param = param
        self.legacy = dict(legacy or {})
        self.noun = noun
        if match not in (None, MATCH_ANY, MATCH_ALL):
            raise ValueError(f'match is {MATCH_ANY!r} or {MATCH_ALL!r}, not {match!r}')
        self.every = match == MATCH_ALL
        self.search = ((query.get(SEARCH_PARAM) or '').strip()
                       if query else '')
        self.selections = []
        self.narrow = []
        for item in self._raw(query, param).split(SEP):
            self._add(self.selections, item)
        for item in self._raw(query, NARROW_PARAM).split(SEP):
            self._add(self.narrow, item)
        for key, legacy_param in self.legacy.items():
            value = (query.get(legacy_param) or '').strip() if query else ''
            if value:
                self._add(self.narrow, f'{key}:{value}')

    @staticmethod
    def _raw(query, param):
        if not query:
            return ''
        if hasattr(query, 'getlist'):
            return SEP.join(v for v in query.getlist(param) if v)
        return query.get(param) or ''

    @staticmethod
    def _add(target, item):
        item = (item or '').strip()
        if not item or ':' not in item:
            return
        key, value = item.split(':', 1)
        pair = (key.strip(), value.strip())
        if pair[0] and pair[1] and pair not in target:
            target.append(pair)

    @property
    def active(self):
        return bool(self.selections or self.narrow)

    def selected(self, key):
        return {v for k, v in self.selections if k == key}

    def encode(self, selections=None):
        sel = self.selections if selections is None else selections
        return SEP.join(f'{k}:{v}' for k, v in sel)

    @property
    def echo(self):
        """The query fragment that reproduces this slice, for urlencode."""
        out = {}
        if self.narrow:
            out[NARROW_PARAM] = self.encode(self.narrow)
        if self.selections:
            out[self.param] = self.encode()
        return out

    def _wanted(self, selections=None):
        wanted = {}
        for key, value in (self.selections if selections is None else selections):
            wanted.setdefault(key, set()).add(value)
        return wanted

    def _in_frame(self, row, by_key):
        for key, value in self.narrow:
            facet = by_key.get(key)
            if facet is None or value not in facet.values(row):
                return False
        return True

    def _failing(self, row, by_key, wanted):
        """The facet keys whose selection the row does not meet. No row
        meets a selection on a key that names no facet of the page (a
        saved link to a view the page no longer offers), as in the
        frame: the filter is stated, so it must hold."""
        out = []
        for key, values in wanted.items():
            facet = by_key.get(key)
            carried = set(facet.values(row)) if facet is not None else set()
            if (not values <= carried) if self.every else (not values & carried):
                out.append(key)
        return out

    def matches(self, row, facets):
        """Whether the row carries every narrowing pair and, for every
        facet with ticked values, one of them (every one of them under
        ``match='all'``)."""
        by_key = {f.key: f for f in facets}
        if not self._in_frame(row, by_key):
            return False
        return not self._failing(row, by_key, self._wanted())

    def apply(self, rows, facets):
        """The rows within the frame that meet the selection; all rows
        when nothing is in force."""
        if not self.active:
            return list(rows)
        return [row for row in rows if self.matches(row, facets)]

    def row_values(self, row, facets):
        """{facet key: [values]} the row carries, the browser's copy of
        what the facets see."""
        out = {}
        for facet in facets:
            values = facet.values(row)
            if values:
                out[facet.key] = list(values)
        return out

    def row_attr(self, row, facets):
        """The row's ``data-if`` attribute value (JSON)."""
        return json.dumps(self.row_values(row, facets), separators=(',', ':'))

    def annotate(self, rows, facets):
        """Set ``if_attr`` and ``if_hidden`` on every row (plain mappings)
        for the template; returns the number initially shown."""
        shown = 0
        for row in rows:
            row['if_attr'] = self.row_attr(row, facets)
            row['if_hidden'] = not self.matches(row, facets)
            shown += 0 if row['if_hidden'] else 1
        return shown

    def _url(self, request, selections, narrow=None, search=True):
        params = request.GET.copy()
        if not search:
            params.pop(SEARCH_PARAM, None)
        for legacy_param in self.legacy.values():
            params.pop(legacy_param, None)
        params.pop(self.param, None)
        params.pop(NARROW_PARAM, None)
        params.pop(MATCH_PARAM, None)
        narrow = self.narrow if narrow is None else narrow
        if narrow:
            params[NARROW_PARAM] = self.encode(narrow)
        if selections:
            params[self.param] = self.encode(selections)
        encoded = params.urlencode()
        return f'{request.path}?{encoded}' if encoded else request.path

    def toggle_url(self, request, key, value):
        pair = (key, value)
        if pair in self.selections:
            sel = [p for p in self.selections if p != pair]
        else:
            sel = self.selections + [pair]
        return self._url(request, sel)

    def clear_facet_url(self, request, key):
        return self._url(request, [p for p in self.selections if p[0] != key])

    def clear_url(self, request):
        """The page with no selection, no frame and no search."""
        return self._url(request, [], narrow=[], search=False)

    def view_url(self, request, pairs):
        """The URL a view's button opens: its pairs as the whole
        selection, no frame; the page with nothing selected when they
        already are the selection."""
        pairs = list(pairs)
        if not self.narrow and sorted(pairs) == sorted(self.selections):
            pairs = []
        return self._url(request, pairs, narrow=[])

    def _labelled(self, pairs, facets):
        by_key = {f.key: f for f in facets}
        out = []
        for key, value in pairs:
            facet = by_key.get(key)
            out.append((facet.label if facet else key,
                        facet.display(value) if facet else value))
        return out

    def narrow_filters(self, facets):
        """(label, shown value) per narrowing pair."""
        return self._labelled(self.narrow, facets)

    def union_filters(self, facets):
        """(label, shown value) per selection, in click order. (The name
        is from the former rule, kept for callers.)"""
        return self._labelled(self.selections, facets)

    def active_filters(self, facets):
        """Every filter in force, the narrowing pairs first: what a
        consumer states about the slice."""
        return self.narrow_filters(facets) + self.union_filters(facets)

    def chips(self, facets, request):
        """One removable chip per filter in force, the frame first:
        its label, shown value, whether it is a frame pair, and the URL
        that drops it."""
        by_key = {f.key: f for f in facets}
        out = []
        for frame, pairs in ((True, self.narrow), (False, self.selections)):
            for key, value in pairs:
                facet = by_key.get(key)
                narrow = [p for p in self.narrow if not (frame and p == (key, value))]
                sel = [p for p in self.selections if frame or p != (key, value)]
                out.append({'key': key, 'raw': value, 'frame': frame,
                            'label': facet.label if facet else key,
                            'value': facet.display(value) if facet else value,
                            'url': self._url(request, sel, narrow=narrow)})
        return out

    def facet_rows(self, rows_all, facets, request, offered=()):
        """Every value of every facet with its count, its toggle URL and
        whether it is ticked. The count is the rows the value would give
        with the frame and the other facets' selections in force (under
        ``match='all'``, the rows now shown that carry it), so it says
        what ticking the value leads to. Nothing disappears: a value
        that would give no row stays listed at zero, as does a value no
        row carries that is ticked, in the frame, or among ``offered``
        (the views' pairs), so every chip has its entry. The search text
        is not counted here; the include's script counts with it."""
        by_key = {f.key: f for f in facets}
        wanted = self._wanted()
        framed = [(row, self._failing(row, by_key, wanted))
                  for row in rows_all if self._in_frame(row, by_key)]
        out = []
        for facet in facets:
            counts = {}
            for row in rows_all:
                for value in facet.values(row):
                    counts.setdefault(value, 0)
            for row, failing in framed:
                if failing and (self.every or failing != [facet.key]):
                    continue
                for value in facet.values(row):
                    counts[value] += 1
            for key, value in (*self.selections, *self.narrow, *offered):
                if key == facet.key:
                    counts.setdefault(value, 0)
            if callable(facet.order):
                keys = sorted(counts, key=facet.order)
            elif facet.order:
                order = {v: i for i, v in enumerate(facet.order)}
                keys = sorted(counts, key=lambda v: (order.get(v, len(order)), v))
            else:
                keys = sorted(counts)
            chosen = self.selected(facet.key)
            out.append((facet.label, {
                'key': facet.key,
                'items': [{'value': facet.display(v), 'raw': v,
                           'count': counts[v],
                           'url': self.toggle_url(request, facet.key, v),
                           'active': v in chosen}
                          for v in keys],
                'all_url': self.clear_facet_url(request, facet.key),
                'all_active': not chosen,
                'selected': len(chosen),
                'find': len(keys) >= FIND_FROM,
            }))
        return out

    def context(self, rows_all, facets, request, pin=False, views=None):
        """The template include's context: facet rows, the chips, the
        counts, the clear-all URL, and the state the include's script
        starts from (the parameter name, the legacy parameters it drops
        from the URL, the selections). ``pin`` seats the count and the
        chips in the site's latched header, for a page with a long
        table. ``views`` are ``View`` objects, offered as buttons."""
        rows_all = list(rows_all)
        views = list(views or [])
        offered = [p for v in views for p in v.pairs]
        return {
            'facet_rows': self.facet_rows(rows_all, facets, request, offered),
            'active_filters': self.active_filters(facets),
            'narrow_filters': self.narrow_filters(facets),
            'union_filters': self.union_filters(facets),
            'chips': self.chips(facets, request),
            'clear_url': self.clear_url(request),
            'active': self.active,
            'total': len(rows_all),
            'shown': sum(1 for row in rows_all if self.matches(row, facets)),
            'param': self.param,
            'narrow_param': NARROW_PARAM,
            'match_param': MATCH_PARAM,
            'every': self.every,
            'pin': bool(pin),
            'views': [{'label': v.label, 'title': v.title,
                       'url': self.view_url(request, v.pairs),
                       'active': (not self.narrow
                                  and sorted(v.pairs) == sorted(self.selections)),
                       'pairs_json': json.dumps([list(p) for p in v.pairs])}
                      for v in views],
            'noun': self.noun,
            'search': self.search,
            'search_param': SEARCH_PARAM,
            'legacy_json': json.dumps(sorted(self.legacy.values())),
            'selections_json': json.dumps([list(p) for p in self.selections]),
            'narrow_json': json.dumps([list(p) for p in self.narrow]),
        }


def echo_query(flt):
    """``&``-ready query string reproducing the slice, or ''."""
    return urlencode(flt.echo) if flt.active else ''
