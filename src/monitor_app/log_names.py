"""The names the Logs page filters by (ACTION_STREAM.md, Consuming the stream).

A record's user and instance are recorded as the writer gave them: a login,
a cron's name, an AI session's note, one process's numbered instance name.
The page groups them when it reads them, the record itself unchanged: a
person under one name whatever login they used, AI sessions, automation, and
an agent without its process number. ``user_label``/``instance_label`` name a
record's group, ``user_q``/``instance_q`` select the records of a filter
value, so a filter's count and its list are the same rows.
"""
import re

from django.db.models import Q

SESSIONS = 'AI sessions'
AUTOMATION = 'Automation'
OTHER = 'Other'
USER_GROUPS = (SESSIONS, AUTOMATION, OTHER)

# Read by Python and by PostgreSQL (``iregex``), so only what both take.
SESSION_RE = r'(^|[^a-z0-9])(swf-[0-9]+|swf-watch|swf-testbed session|claude|codex|mcp)([^a-z]|$)'
AUTOMATION_RE = (r'(^|_)cron$|[-_](reporter|sweep|sweeper|cleanup|harness|watch|diagnosis)$'
                 r'|^autoseed$|^(auto|inventory):')

# The standing components of the production action stream. A record whose
# instance is not here was written by a session or a one-off tool and is
# filtered with the rest of those; a new component is added here.
COMPONENTS = frozenset({
    'api', 'assessment-harness', 'assessment-trigger', 'campaign-analytics',
    'canary-agent', 'catalog-sync', 'front', 'gke_pilots', 'live-watch',
    'mcp', 'node-guard', 'ops-agent', 'pcs', 'prod-watch', 'prodops-agent',
    'report', 'request-sizes', 'storage-doors', 'web',
})
BY_HAND = 'Sessions and one-off tools'

# An agent's instance name is <agent>-<login>-<number>, a new number at
# every start.
_NUMBERED = re.compile(r'^(.+)-\d+$')
_AGENT_USER = re.compile(r'-([^-]+)-\d+$')


def people():
    """({login: person's name}, {person's name: [logins]}): the accounts,
    joined by full name, and the logins the System page's
    ``panda_user_equivalences`` gives one person."""
    from django.contrib.auth import get_user_model

    from .panda.queries import _user_equivalences

    names = {}
    for username, first, last in get_user_model().objects.values_list(
            'username', 'first_name', 'last_name'):
        names[username] = f'{first} {last}'.strip() or username
    for display, logins in _user_equivalences()[0].items():
        for login in logins:
            names[login] = display
    for display in set(names.values()):
        names.setdefault(display, display)
    logins = {}
    for login, display in names.items():
        logins.setdefault(display, []).append(login)
    return names, logins


def recorded_user(instance_name, extra):
    """The user a record carries: the requester of an action record, else
    the login in a testbed agent's instance name."""
    username = str((extra or {}).get('username') or '')
    if username:
        return username
    m = _AGENT_USER.search(instance_name or '')
    return m.group(1) if m else ''


def user_label(username, names, *, agent=False):
    """The User filter's name for a recorded user. ``agent``: the login came
    from an agent's instance name, so it is a login, known or not."""
    if not agent:
        if re.search(SESSION_RE, username, re.IGNORECASE):
            return SESSIONS
        if re.search(AUTOMATION_RE, username, re.IGNORECASE):
            return AUTOMATION
    return names.get(username) or (username if agent else OTHER)


def user_filter_value(value, names):
    """The filter value that selects ``value``: a person's login becomes
    the person; a group or any other recorded name stays itself."""
    if not value or value in USER_GROUPS:
        return value or ''
    label = user_label(value, names)
    return value if label in USER_GROUPS else label


def user_q(value):
    """The records of one User filter value: a person, a group, or one
    recorded name exactly."""
    recorded = 'extra_data__username'
    session = Q(**{f'{recorded}__iregex': SESSION_RE})
    automation = Q(**{f'{recorded}__iregex': AUTOMATION_RE})
    if value == SESSIONS:
        return session
    if value == AUTOMATION:
        return automation & ~session
    names, logins = people()
    if value == OTHER:
        return (Q(**{f'{recorded}__isnull': False}) & ~Q(**{recorded: ''})
                & ~session & ~automation & ~Q(**{f'{recorded}__in': sorted(names)}))
    mine = sorted(logins.get(user_filter_value(value, names)) or [value])
    agents = '|'.join(re.escape(login) for login in mine)
    return (Q(**{f'{recorded}__in': mine})
            | Q(instance_name__regex=rf'-({agents})-[0-9]+$'))


def instance_label(app_name, instance_name):
    """The Instance filter's name for a recorded instance."""
    if app_name == 'epicprod':
        return instance_name if instance_name in COMPONENTS else BY_HAND
    m = _NUMBERED.match(instance_name or '')
    return m.group(1) if m else instance_name


def instance_q(value):
    """The records of one Instance filter value: a component, an agent
    whatever its process number, one process exactly, or the records of
    sessions and one-off tools."""
    if value == BY_HAND:
        return Q(app_name='epicprod') & ~Q(instance_name__in=sorted(COMPONENTS))
    return Q(instance_name=value) | (
        Q(instance_name__startswith=f'{value}-')
        & Q(instance_name__regex=rf'^{re.escape(value)}-[0-9]+$'))


def grouped(counts):
    """[(label, count)] summed by label, the groups after the names,
    largest first."""
    total = {}
    for label, count in counts:
        total[label] = total.get(label, 0) + count
    last = (*USER_GROUPS, BY_HAND)
    return sorted(total.items(), key=lambda i: (
        last.index(i[0]) + 1 if i[0] in last else 0, -i[1], i[0]))
