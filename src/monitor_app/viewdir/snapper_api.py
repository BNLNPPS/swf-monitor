"""Snapper temporal-query REST adapters (snapper-ai PLAN.md Phase 5).

Thin transports over ``snapper_ai.queries``: each endpoint parses and
validates its parameters, calls the generic query, and returns the typed
evidence envelope's serialization unchanged — actual snap times,
schema/policy versions, provenance, hashes, and observer coverage are
the contract, and no adapter may present inferred continuity as fact.

Read-open like the rest of the monitor's read surfaces; errors are
explicit JSON, never empty results.
"""

from django.http import JsonResponse
from django.utils.dateparse import parse_datetime
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny

from snapper_ai.queries import (InvalidQuery, SnapNotFound, SnapperError,
                                changes_between, component_history,
                                context_around, latest, state_at)

from ..snapper_resolvers import annotate_references


def _parse_time(raw, label):
    value = parse_datetime(str(raw or '').strip())
    if value is None:
        raise InvalidQuery(
            f'{label} must be an ISO 8601 datetime, e.g. 2026-07-23T04:00:00Z')
    if value.tzinfo is None:
        raise InvalidQuery(f'{label} must carry an explicit timezone offset')
    return value


def _run(query):
    try:
        result = query()
    except InvalidQuery as e:
        return JsonResponse({'error': str(e)}, status=400)
    except SnapNotFound as e:
        return JsonResponse({'error': str(e)}, status=404)
    except SnapperError as e:
        return JsonResponse({'error': str(e)}, status=500)
    payload = result.as_dict()
    return JsonResponse(payload, json_dumps_params={'default': str})


def snapper_latest(request, scope):
    """GET /api/snapper/<scope>/latest/"""
    return _run(lambda: latest(scope))


def _run_dict(query):
    """As _run, for products that return plain dicts."""
    try:
        payload = query()
    except InvalidQuery as e:
        return JsonResponse({'error': str(e)}, status=400)
    except SnapNotFound as e:
        return JsonResponse({'error': str(e)}, status=404)
    except SnapperError as e:
        return JsonResponse({'error': str(e)}, status=500)
    return JsonResponse(payload, json_dumps_params={'default': str})


def snapper_series(request, scope):
    """GET /api/snapper/<scope>/series/?focus=<view>&window=24h
    [&selection=a,b][&<selector param>=value]

    The focus view's series product as data — the same cached product
    the page plots (snapper-ai PLAN.md section 9)."""
    from snapper_ai.products import series_product

    def query():
        focus = (request.GET.get('focus') or '').strip()
        if not focus:
            raise InvalidQuery('focus names the view, e.g. focus=platform')
        reserved = {'focus', 'window', 'selection'}
        selectors = {k: v for k, v in request.GET.items()
                     if k not in reserved}
        return series_product(
            scope, focus, window=request.GET.get('window') or '24h',
            selection=request.GET.get('selection'), selectors=selectors)
    return _run_dict(query)


def snapper_cut_summary(request, scope):
    """GET /api/snapper/<scope>/cut-summary/?focus=<view>&time=<ISO>
    [&since=<ISO>]

    The summary at a cut as data: each plotted metric's value at the
    instant, its delta, and its statistics since the basis."""
    from snapper_ai.products import cut_summary

    def query():
        focus = (request.GET.get('focus') or '').strip()
        if not focus:
            raise InvalidQuery('focus names the view, e.g. focus=platform')
        since = request.GET.get('since')
        return cut_summary(
            scope, focus, _parse_time(request.GET.get('time'), 'time'),
            since=_parse_time(since, 'since') if since else None)
    return _run_dict(query)


def snapper_state_at(request, scope):
    """GET /api/snapper/<scope>/state-at/?time=<ISO 8601>"""
    return _run(lambda: state_at(scope, _parse_time(
        request.GET.get('time'), 'time')))


def snapper_component_history(request, scope):
    """GET /api/snapper/<scope>/history/?component=&start=&end=
    [&include_unchanged=1]"""
    def query():
        component = str(request.GET.get('component') or '').strip()
        if not component:
            raise InvalidQuery('component is required')
        return component_history(
            scope, component,
            _parse_time(request.GET.get('start'), 'start'),
            _parse_time(request.GET.get('end'), 'end'),
            suppress_unchanged_baselines=(
                request.GET.get('include_unchanged') != '1'),
        )
    return _run(query)


def snapper_changes_between(request, scope):
    """GET /api/snapper/<scope>/changes/?start=&end="""
    return _run(lambda: changes_between(
        scope,
        _parse_time(request.GET.get('start'), 'start'),
        _parse_time(request.GET.get('end'), 'end')))


def system_status_history(request):
    """GET /api/system-status/history/?name=&start=&end=&limit=

    Read surface for the append-only health observations — the
    authoritative event stream behind the assessed health component
    (resolver swf-system-status-history).
    """
    from ..models import SystemStatusHistory

    rows = SystemStatusHistory.objects.order_by('-checked_at')
    name = (request.GET.get('name') or '').strip()
    if name:
        rows = rows.filter(name=name)
    raw_start = request.GET.get('start')
    raw_end = request.GET.get('end')
    try:
        if raw_start:
            rows = rows.filter(checked_at__gte=_parse_time(raw_start, 'start'))
        if raw_end:
            rows = rows.filter(checked_at__lt=_parse_time(raw_end, 'end'))
    except InvalidQuery as e:
        return JsonResponse({'error': str(e)}, status=400)
    try:
        limit = min(int(request.GET.get('limit') or 500), 2000)
    except ValueError:
        return JsonResponse({'error': 'limit must be an integer'}, status=400)
    if limit < 0:
        return JsonResponse({'error': 'limit must be non-negative'},
                            status=400)
    observations = list(rows.values(
        'name', 'category', 'status', 'summary', 'checked_at')[:limit])
    return JsonResponse({'count': len(observations),
                         'observations': observations},
                        json_dumps_params={'default': str})


def snapper_context(request, scope):
    """GET /api/snapper/<scope>/context/?time=<ISO>[&window=seconds]

    State at the instant, changes in the window around it, and event
    references with their SWF resolver transports attached.
    """
    import math

    try:
        window = float(request.GET.get('window') or 3600)
    except ValueError:
        return JsonResponse({'error': 'window must be a number of seconds'},
                            status=400)
    if not math.isfinite(window) or window <= 0:
        return JsonResponse({'error': 'window must be a positive finite '
                                      'number of seconds'}, status=400)
    try:
        result = context_around(
            scope, _parse_time(request.GET.get('time'), 'time'), window)
    except InvalidQuery as e:
        return JsonResponse({'error': str(e)}, status=400)
    except SnapNotFound as e:
        return JsonResponse({'error': str(e)}, status=404)
    except (SnapperError, ValueError) as e:
        return JsonResponse({'error': str(e)}, status=500)
    payload = result.as_dict()
    payload['references'] = annotate_references(payload['references'])
    return JsonResponse(payload, json_dumps_params={'default': str})


def segfault_catalog_api(request):
    """GET /api/segfaults/?status=&class=&limit=

    The segfault catalog (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md) for
    out-of-process consumers, the payload of panda_segfault_catalog.
    """
    from ..segfaults import catalog
    try:
        limit = int(request.GET.get('limit') or 200)
    except ValueError:
        return JsonResponse({'error': 'limit must be an integer'}, status=400)
    if limit < 1:
        return JsonResponse({'error': 'limit must be positive'}, status=400)
    rows, counts = catalog(status=request.GET.get('status') or None,
                           class_hint=request.GET.get('class') or None,
                           limit=min(limit, 2000))
    return JsonResponse({'class_counts': counts, 'total_count': len(rows),
                         'signatures': rows},
                        json_dumps_params={'default': str})


def segfault_signature_api(request, key):
    """GET /api/segfaults/<key>/?jobs_limit=

    One crash signature with its crashed jobs, the payload of
    panda_segfault_signature.
    """
    from ..segfaults import signature_detail
    try:
        jobs_limit = min(int(request.GET.get('jobs_limit') or 200), 5000)
    except ValueError:
        return JsonResponse({'error': 'jobs_limit must be an integer'}, status=400)
    if jobs_limit < 0:
        return JsonResponse({'error': 'jobs_limit must not be negative'}, status=400)
    detail = signature_detail(key, jobs_limit=jobs_limit)
    if detail is None:
        return JsonResponse({'error': f'no crash signature {key}'}, status=404)
    return JsonResponse(detail, json_dumps_params={'default': str})


@api_view(['GET', 'POST'])
@authentication_classes([SessionAuthentication, TokenAuthentication])
@permission_classes([AllowAny])
def segfault_findings_api(request):
    """GET /api/segfaults/findings/ — the curated findings joined to the
    catalog (the payload of panda_segfault_findings).
    POST, under a token or a signed-in account with authority: create or
    update one finding; JSON body {name, title, what, date, frame, stage,
    class, action, standing, fix, notes, sources, signatures,
    model_reading, changed_by}."""
    import json as _json
    from ..segfaults import findings, set_finding
    if request.method == 'GET':
        entries, error = findings()
        return JsonResponse({'findings': entries, 'error': error or None},
                            json_dumps_params={'default': str})
    # A DRF view, so a token POST needs no CSRF cookie while a session POST
    # keeps CSRF protection (SessionAuthentication enforces it).
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'a token or a signed-in account is required'}, status=403)
    token_ok = request.auth is not None
    try:
        body = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'error': 'the body must be JSON'}, status=400)
    name = str(body.get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)
    fields = {k: body[k] for k in ('title', 'what', 'date', 'frame', 'stage', 'class', 'action',
                                   'standing', 'fix', 'notes', 'sources', 'signatures',
                                   'model_reading', 'detector_components', 'detector_point',
                                   'detector_geometry') if k in body}
    if not fields:
        return JsonResponse({'error': 'nothing to set'}, status=400)
    who = (str(body.get('changed_by') or request.user.username) if token_ok
           else request.user.username)
    try:
        entry, created = set_finding(name, fields, who)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse({'name': name, 'created': created, 'versions': entry.versions.count(),
                         'title': entry.title, 'standing': entry.status})


def _delegation_body(request):
    """The JSON object body and the acting account. The caller acts as
    the account it authenticated as, by token or by session: the delegate
    and group checks are made against that account, so a body cannot name
    another."""
    import json as _json
    if not request.user.is_authenticated:
        return None, None, JsonResponse({'error': 'a token or a signed-in account is required'}, status=403)
    try:
        body = _json.loads(request.body or b'{}')
    except ValueError:
        return None, None, JsonResponse({'error': 'the body must be JSON'}, status=400)
    if not isinstance(body, dict):
        return None, None, JsonResponse({'error': 'the body must be a JSON object'}, status=400)
    return body, request.user.username, None


@api_view(['POST'])
@authentication_classes([SessionAuthentication, TokenAuthentication])
@permission_classes([AllowAny])
def segfault_delegate_api(request, name):
    """POST /api/segfaults/findings/<name>/delegations/ — delegate the
    finding (its name or f-N) to a person or a delegate group, JSON body
    {delegate, ask}, acting as the caller (swf-epicprod
    docs/SEGFAULT_DELEGATION.md)."""
    from ..segfaults import delegate_finding
    body, who, refused = _delegation_body(request)
    if refused:
        return refused
    try:
        return JsonResponse(delegate_finding(name, body.get('delegate'), body.get('ask'), who))
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


@api_view(['POST'])
@authentication_classes([SessionAuthentication, TokenAuthentication])
@permission_classes([AllowAny])
def segfault_delegation_reply_api(request, name, delegation_id):
    """POST /api/segfaults/findings/<name>/delegations/<id>/ — the
    delegate's reply, JSON body {state: accepted|answered|returned, text},
    acting as the caller."""
    from ..segfaults import reply_delegation
    body, who, refused = _delegation_body(request)
    if refused:
        return refused
    try:
        return JsonResponse(reply_delegation(name, delegation_id, body.get('state'),
                                             body.get('text'), who))
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


@api_view(['GET'])
@authentication_classes([SessionAuthentication, TokenAuthentication])
@permission_classes([AllowAny])
def segfault_delegations_api(request):
    """GET /api/segfaults/delegations/?person=<account>&open=1 — the
    delegations, open ones first, and the group registry (the payload of
    panda_segfault_delegations)."""
    from ..segfaults import delegate_groups, delegations
    person = (request.GET.get('person') or '').strip() or None
    open_only = request.GET.get('open') in ('1', 'true', 'yes')
    return JsonResponse({'delegations': delegations(person=person, open_only=open_only),
                         'groups': delegate_groups()})
