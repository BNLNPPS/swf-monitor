# Inclusive filter

A facet filter of checklists, one per column, applied in the browser.
`monitor_app/inclusive_filter.py` and the include
`monitor_app/_inclusive_filter.html`; first used on the campaign plan
page (swf-epicprod `pcs/views.py`, `pcs_campaign_plan`).

## Behavior

- A row of buttons, one per facet, beside the search box. A button
  opens the facet's checklist: every value with a tick box and a count;
  a list of eight values or more carries a find box. One checklist is
  open at a time; a click elsewhere, Escape or tabbing out closes it. A button whose
  facet has ticked values is filled and shows how many.
- Ticked values of one facet are alternatives; facets narrow each
  other. Requestor INCLUSIVE and EDT with Beam 18x275 shows the rows of
  either group at that beam. With nothing ticked every row is shown.
- Every value stays listed. Its count is the number of rows it would
  give with the frame, the search and the other facets' selections in
  force, so it says what a tick leads to; a value that would give no
  row is greyed, and can still be ticked.
- The selection shows as chips beside the shown count ("42 of 579
  configurations", in the page's own noun: `InclusiveFilter(...,
  noun=...)`, default "rows"), one chip per ticked value in click
  order, each with a × that removes it; the search text is a chip too.
  Clear all clears everything. When no row matches, a note says so and
  offers Clear all.
- A page with a long table seats the count and the chips in the site's
  latched header (`context(..., pin=True)`), so the selection stays in
  view while the rows scroll. The line keeps one height, so a tick
  never moves the page: the chips scroll sideways in it, and the count
  and Clear all stay in place.
- A page may offer views (`context(..., views=[View(label, pairs,
  title)])`): named selections as one-click buttons under the bar. A
  view replaces the selection and drops the frame; a click on the view
  in force clears it.
- A page whose rows carry several values of a facet and whose reader
  wants the rows carrying every ticked value fixes that rule:
  `InclusiveFilter(..., match='all')`. Counts are then the rows now
  shown that carry the value. What's new uses it for its tags.
- A click costs no request. The server renders every row once with its
  facet values and the initial hidden state; the include's script
  applies each click to the page: the ticks, the rows, the counts, the
  chips, the URL.

## URL contract

One parameter carries the state: `f`, the selections as `facet:value`
pairs joined by `|`, in click order, rewritten with `replaceState` on
every click, so the address bar always holds the current state and a
bookmark or a link sent to someone opens it. Back leaves the page.

    ?f=requestor:INCLUSIVE|requestor:EDT|beam:18x275

A `match` parameter in a link is not read and is dropped from the URLs
the filter writes: every link opens by the rule above, so one with
values in several facets shows the rows carrying a value of each. Rows
carrying two values of one facet at once are asked for with the frame
(`n=requestor:INCLUSIVE|requestor:EDT`).

No row meets a pair whose key names no facet of the page, in `f` or in
`n`: a saved link to a filter the page no longer offers opens an empty
table with its chips and Clear all, never the whole table under a
filter that is not applied.

A link may frame the page with `n`, the same syntax: pairs every row
must carry, which is what a count on another page means (the completion
panel's "priority 1, below target" cell opens exactly the rows it
counts). The frame shows as chips of its own colour; each × drops one
pair and Clear all drops the frame.

A page that previously carried one parameter per facet lists them in
`legacy`. They are read into the frame and dropped from the URLs the
filter writes; old links open exactly what they opened before.
Consumers that carry a page's filter state forward (the campaign
plan's Time history embed and the Snapper Campaign focus view) carry
`n` and `f`. The search, `q`, narrows the table in the browser only: no
consumer carries it and the server-side apply does not read it, so the
counts the server renders are without it and the script recounts on
load. A value containing `|` cannot be encoded; no filtered value on
the plan carries one.

## Usage

    from monitor_app.inclusive_filter import Facet, InclusiveFilter

    facets = [
        Facet('process', 'Process', lambda r: r['process']),
        Facet('requestor', 'Requestor',
              lambda r: r['requestors'] or ['Unassigned']),
        Facet('status', 'Status', lambda r: slug_of.get(r['status']),
              display=lambda v: label_of.get(v, v), order=[...slugs...]),
    ]
    flt = InclusiveFilter(request.GET, legacy={'process': 'process'})
    shown = flt.annotate(rows_all, facets)     # row['if_attr'], row['if_hidden']
    context['inclusive_filter'] = flt.context(rows_all, facets, request)

In the template, the include above the table and two things on every
row:

    {% include 'monitor_app/_inclusive_filter.html' %}
    ...
    <tr data-if="{{ r.if_attr }}"{% if r.if_hidden %} class="swf-if-hidden"{% endif %}>

An element with class `swf-if-shown` receives the shown count, as the
include's own count does. Page
scripts that must follow the selection listen for the `swf-if-change`
event on `document`, whose `detail` carries `selections`, `query` (the
`f=...` fragment, URL-encoded) and `shown`, and read the visible rows as
`tr[data-if]:not(.swf-if-hidden)`. A page with its own row selection
(tick boxes, select all) restricts it to visible rows the same way.

Rows live in the house sortable tables (DataTables through
`swf-sortable`), which move row nodes on a sort and never recreate them,
so the hidden class survives sorting; the include restripes the visible
rows after each change and after each sort.

`Facet(key, label, values, display=None, order=None)`: `values(row)`
returns the value or values a row carries (several for a
multi-membership axis; None or empty for none); `display` maps a stored
value to its shown form; `order` is a list of values or a sort key,
else values sort. `InclusiveFilter.echo` is the query fragment that
reproduces the slice, for `urlencode`; `matches`, `apply`,
`active_filters`, `chips`, and the link builders `toggle_url`,
`clear_facet_url`, `view_url` and `clear_url` serve the server side and
the no-script fallback: the checklists are `details` elements and every
value, chip and view is an anchor with a server URL, so a middle click
opens the right page.

## Pages

| Page | Since |
|---|---|
| Campaign plan (`/pcs/plan/`), both the plan and the assembly view; its delivery map follows the selection through the Snapper embed's `setHidden` hook (snapper-ai docs/INTEGRATION.md § 4) | 2026-09-10 |
| What's new (`/help/whats-new/`), fixed to every ticked value (`match='all'`) | 2026-10-30 |

Other pages switch as decided, one at a time, by replacing their facet
construction with the calls above.

## The narrowing filter

The other house filter, for the operations views: a selection narrows.
`monitor_app/narrowing_filter.py` and the include
`monitor_app/_narrowing_filter.html`; first used on the segfault catalog
(`monitor_app/viewdir/pandamon.py`, `panda_segfaults`).

The two filters differ in form. The inclusive filter serves a view
with many facets and long value lists where the reader assembles the
set to look at (the campaign plan): a checklist per facet, several
values of a facet at once, the selection as chips. The narrowing filter
serves a view where the reader asks what a slice looks like (the
operations views): every value on the page as a bar, one value per
facet, and every bar re-counts within the selection. A facet's
own bar counts within the other facets' selections, so its alternatives
stay listed with the count each would give; the other bars count
within the whole selection. Picking a queue on the catalog leaves the
class bar showing the classes of that queue's crashes.

### URL contract

One parameter per facet, its key the facet key, one value
(`?class=sparse&queue=NERSC_Perlmutter_epic`); `q` a free-text search
over every column. A click on the selected value clears it, as in the
inclusive filter; a click on another value replaces the selection. Every bar anchor is a server URL carrying the whole
selection, so the filter works without script and a middle click opens
the right page. Clear all returns to the page's path. A page can retain
the time window on every link and the search form with
`NarrowingFilter(request.GET, facets, preserve=('hours',))`. Values with
zero matches stay visible on a bookmarked view so clearing a selection
can restore their counts without a page reload.

### Usage

    from monitor_app.narrowing_filter import Facet, NarrowingFilter

    facets = [
        Facet('class', 'Class', lambda r: r['class'],
              display=lambda v: labels.get(v, v), order=[...values...]),
        Facet('queue', 'Queue', lambda r: r['queues'] or None),
    ]
    flt = NarrowingFilter(request.GET, facets)
    shown = flt.annotate(rows_all, facets)      # row['nf_attr'], row['nf_hidden']
    context['narrowing_filter'] = flt.context(rows_all, facets, request)

In the template, `{% include 'monitor_app/_narrowing_filter.html' %}`
above the table renders the bars in the house filter-bar markup, the
search box, and the active-filters line; every row carries
`data-nf="{{ r.nf_attr }}"` and the class `swf-nf-hidden` when
`r.nf_hidden` (`flt.annotate(rows_all, facets)` sets both and returns
the number initially shown), and an element with class `swf-nf-shown`
receives the shown count. As with the inclusive filter, a click costs
no request: the server renders every row once with the request's
selection applied (the no-script state, and what a link opens), and
the include's script hides and shows rows, recounts every bar within
the selection, and rewrites the URL with `replaceState`; the `swf-nf-change`
event on `document` carries the selection, the search and the shown
count to page scripts. `Facet` is the same class both filters use.

### Pages

| Page | Since |
|---|---|
| Segfault catalog (`/panda/segfaults/`) | 2026-09-11 |
| Physics activity (`/logs/physics-live/`) | 2026-12-19 |

The ePIC queues page and the physics-configuration page carry their own
inline bars, counted over the full set; they switch when named.
