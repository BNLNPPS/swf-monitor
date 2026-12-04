"""Authority — who may act on the system, as distinct from who may watch it.

Reading swf-monitor needs a signed-in account and nothing more, at every
level, so collaborators outside the `eic` GitHub organisation keep their
monitoring view. Acting on the system needs authority, held per account as
``UserPreference.prefs['authority']`` in two fields:

``eic``     unset | true | false        written only by swf-remote's sign-in sweep
``rights``  unset | read | basic | ops  written only by a person, in the User admin page

    may act  =  rights != 'read'  and  (eic is True or rights in ('basic', 'ops'))

Provenance is carried by which field a value sits in, not by a set-by marker.
The sweep maintains ``eic`` and nothing else, so an administrative grant
cannot be undone by a later sign-in; a person maintains ``rights`` and nothing
else, so a member who leaves the organisation loses authority at their next
sign-in with no one acting. ``rights: read`` is an explicit veto that outranks
``eic`` — the way to stop a member of the organisation from acting.
``rights: unset`` is the ordinary state of a member, who draws authority from
``eic`` alone.

Each level names what the person may do rather than what they may not,
because they read it on their own account page: ``read``, not "none". Both
fields default to unset, and an account with no record resolves to unable to
act, so a capability nobody declared is refused rather than exposed.

Model and rollout: docs/AUTHORITY.md.
"""

from django.db import transaction

AUTHORITY_KEY = 'authority'

#: Rights levels, least to most. Unset is the absence of the field, and is
#: not a level: an ordinary member holds no rights and acts on ``eic`` alone.
RIGHTS_READ = 'read'
RIGHTS_BASIC = 'basic'
RIGHTS_OPS = 'ops'
RIGHTS_VALUES = (RIGHTS_READ, RIGHTS_BASIC, RIGHTS_OPS)

#: Rights that confer authority on their own, without organisation membership.
RIGHTS_GRANTING = (RIGHTS_BASIC, RIGHTS_OPS)

#: Roles: flags beside the rights level, held together or apart. Set by a
#: person on the User admin page, never by the sign-in sweep.
#:
#: PAC, the physics analysis coordinator: priority setting on requests
#: needs it, or the operations role (the physics coordinator's
#: requirement, 2026-09-10: coordinators only, since anyone may otherwise
#: raise their own request in good faith).
PAC_KEY = 'pac'
PAC_MEANING = ('Set request priorities, as a physics analysis coordinator '
               '(PAC).')
#: Operations: administers accounts on the User admin page and sets
#: priorities. Confers authority to act on its own. The role replaces the
#: former ``rights: ops`` rung, which is still read as the role.
OPS_KEY = 'ops'
OPS_MEANING = ('Act on the production system, administer accounts, and set '
               'request priorities, as operations.')
ROLE_KEYS = (PAC_KEY, OPS_KEY)
#: Convener: the physics working groups an account convenes, a list of PWG
#: names granted by hand on the User admin page. A convener of a PWG a
#: request names may record a review of it (approved or returned, with a
#: comment). The review is informational: nothing is gated on it (Torre
#: Wenaus, 2026-12-01).
CONVENER_KEY = 'convener'
CONVENER_MEANING = ('Review requests of the working groups convened, as a '
                    'PWG convener.')

#: What a person may do at each level, as they read it on their account page.
RIGHTS_MEANING = {
    RIGHTS_READ: 'Read monitoring information. Actions are withheld.',
    RIGHTS_BASIC: 'Act on the production system.',
    RIGHTS_OPS: 'Act on the production system, and administer accounts.',
}

#: Tunnel identity swf-remote presents when it writes the observed field. It
#: is a service name, never a person, so a request carrying a signed-in
#: person's identity cannot write authority even if the endpoint is ever
#: reachable through the proxy.
AUTHORITY_WRITER = 'swf-remote-authority'


class AuthorityError(ValueError):
    """Malformed authority input."""


def empty_authority():
    """The record an account with nothing written resolves to."""
    return {'eic': None, 'rights': None, 'github': '', 'eic_at': '',
            'check_failed': '', 'check_failed_at': '',
            'pac': False, 'ops': False, 'convener': []}


def _record_from(stored):
    record = empty_authority()
    if not isinstance(stored, dict):
        return record
    eic = stored.get('eic')
    if isinstance(eic, bool):
        record['eic'] = eic
    rights = stored.get('rights')
    if rights in RIGHTS_VALUES:
        record['rights'] = rights
    record['pac'] = stored.get(PAC_KEY) is True
    convener = stored.get(CONVENER_KEY)
    if isinstance(convener, list):
        record['convener'] = [g for g in convener if isinstance(g, str) and g.strip()]
    # The former rights rung reads as the role, so a record written before
    # the roles existed keeps what it had.
    record['ops'] = stored.get(OPS_KEY) is True or rights == RIGHTS_OPS
    for field in ('github', 'eic_at', 'check_failed', 'check_failed_at'):
        value = stored.get(field)
        if isinstance(value, str):
            record[field] = value
    return record


def get_authority(username):
    """The authority record for ``username``; unset fields read as None."""
    from .models import UserPreference

    if not username:
        return empty_authority()
    row = UserPreference.objects.filter(username=username).first()
    return _record_from((row.prefs or {}).get(AUTHORITY_KEY) if row else None)


def all_authority():
    """``{username: record}`` for every account carrying an authority record.

    An account absent from the map has nothing written: both fields unset,
    and unable to act until one of them is.
    """
    from .models import UserPreference

    out = {}
    for username, prefs in UserPreference.objects.values_list(
            'username', 'prefs'):
        stored = (prefs or {}).get(AUTHORITY_KEY)
        if isinstance(stored, dict):
            out[username] = _record_from(stored)
    return out


def may_act(record):
    """Whether an authority record confers authority to act.

    Takes a record from ``get_authority`` or a username.
    """
    if not isinstance(record, dict):
        record = get_authority(record)
    if record.get('rights') == RIGHTS_READ:
        return False
    return (record.get('eic') is True or record.get('rights') in RIGHTS_GRANTING
            or record.get('ops') is True)


def is_ops(record):
    """Whether a record carries the operations role."""
    if not isinstance(record, dict):
        record = get_authority(record)
    return record.get('ops') is True


def is_pac(record):
    """Whether a record carries the physics analysis coordinator role."""
    if not isinstance(record, dict):
        record = get_authority(record)
    return record.get('pac') is True


def may_set_priority(record):
    """Whether an account may set request priorities: it may act, and it
    is a physics analysis coordinator or holds operations rights."""
    if not isinstance(record, dict):
        record = get_authority(record)
    return may_act(record) and (is_pac(record) or is_ops(record))


PRIORITY_REFUSAL = ('Request priorities are set by the physics analysis '
                    'coordinators (PAC). Your account does not hold that '
                    'role; a coordinator or an administrator can grant it '
                    'on the User admin page.')


#: The SysConfig knob that turns refusal on. Until it is true the gates
#: observe: a refusal they would have made is logged and the request goes
#: through, so the rule is proven against live traffic before it bites.
ENFORCE_KEY = 'authority_enforce'

JOIN_URL = 'https://eic.github.io/documentation/getstarted.html'


def enforcing():
    """Whether the gates refuse, or only observe."""
    from .models import SysConfig

    return bool(SysConfig.get_setting(ENFORCE_KEY, False))


def refusal_text(username):
    """What a person who may not act is told, with the way forward.

    GitHub has no self-service join, so the text names the login that was
    checked and links the procedure rather than leaving a bare refusal.
    """
    record = get_authority(username)
    login = record['github'] or username
    if record['rights'] == RIGHTS_READ:
        return ('Your account is set to read on this system: you may read '
                'monitoring information, and actions against the production '
                'system are withheld. An administrator can change that on '
                'the User admin page.')
    if record['eic'] is False:
        return (f'Your GitHub account {login} is not a member of the eic '
                'organization. ePIC production monitoring requires membership '
                'for actions against the production system; reading '
                'monitoring information does not. The joining procedure is on '
                f'the ePIC Software & Computing Get Started page, {JOIN_URL} '
                '(see "Join GitHub"). Once you have been added, sign in again '
                'and your account will work.')
    return (f'No eic organization membership has been recorded for {login}. '
            'Membership is checked when you sign in through '
            'epic-devcloud.org; reading monitoring information needs no '
            'membership, actions against the production system do. The '
            'joining procedure is on the ePIC Software & Computing Get '
            f'Started page, {JOIN_URL} (see "Join GitHub").')


def _write(username, changes):
    from .models import UserPreference

    if not username:
        raise AuthorityError('username is required')
    with transaction.atomic():
        row, _ = UserPreference.objects.select_for_update().get_or_create(
            username=username, defaults={'prefs': {}})
        prefs = dict(row.prefs or {})
        stored = prefs.get(AUTHORITY_KEY)
        record = dict(stored) if isinstance(stored, dict) else {}
        for field, value in changes.items():
            if value is None:
                record.pop(field, None)
            else:
                record[field] = value
        prefs[AUTHORITY_KEY] = record
        row.prefs = prefs
        row.save(update_fields=['prefs', 'updated_at'])
    return _record_from(prefs[AUTHORITY_KEY])


def set_eic(username, eic, github=None):
    """Record observed `eic` organisation membership. The sweep's setter.

    Writes the observed field and the GitHub login it was observed for, and
    nothing else: a sign-in cannot alter granted rights. ``eic=None`` clears
    the field back to unset.

    The account need not exist: the record is keyed by username string, so an
    account created later already carries what was written for the name.
    """
    from django.utils import timezone

    if eic is not None and not isinstance(eic, bool):
        raise AuthorityError(
            f'eic must be true, false or null, got {type(eic).__name__}')
    # The sweep runs at sign-in, so the moment membership was last observed
    # is the moment the person last signed in — the only sign-in time this
    # side can know, since a proxied request never opens a session here.
    # A completed observation supersedes any earlier failed one.
    changes = {'eic': eic, 'eic_at': timezone.now().isoformat(),
               'check_failed': None, 'check_failed_at': None}
    if github is not None:
        if not isinstance(github, str):
            raise AuthorityError(
                f'github must be a string, got {type(github).__name__}')
        changes['github'] = github or None
    return _write(username, changes)


def set_check_failed(username, reason, github=None):
    """Record that a sign-in's membership check did not complete.

    The sweep's second setter. It stamps the reason and the time and leaves
    ``eic`` as it was: a check that reached no answer is not an observation,
    and recording a negative on a revoked token or a network failure would
    strip access from an account that holds it. The next completed check
    (``set_eic``) clears both fields; until then the failure is surfaced by
    the ``authority_check`` alarm and on the User admin page.
    """
    from django.utils import timezone

    if not isinstance(reason, str) or not reason.strip():
        raise AuthorityError('check_failed must be a nonempty reason')
    changes = {'check_failed': reason.strip()[:500],
               'check_failed_at': timezone.now().isoformat()}
    if github is not None:
        if not isinstance(github, str):
            raise AuthorityError(
                f'github must be a string, got {type(github).__name__}')
        changes['github'] = github or None
    return _write(username, changes)


def set_role(username, role, held):
    """Grant or clear a role (``pac`` or ``ops``). A person's setter, like
    ``set_rights``; ``held=False`` or None clears it. Clearing ``ops`` on a
    record still carrying the former ``rights: ops`` rung lowers that rung
    to ``basic``, so the clearing is not undone by the compatibility read."""
    if role not in ROLE_KEYS:
        raise AuthorityError(f'role must be one of {ROLE_KEYS}, got {role!r}')
    if held is not None and not isinstance(held, bool):
        raise AuthorityError(
            f'{role} must be true, false or null, got {type(held).__name__}')
    changes = {role: True if held else None}
    if role == OPS_KEY and not held \
            and get_authority(username).get('rights') == RIGHTS_OPS:
        changes['rights'] = RIGHTS_BASIC
    return _write(username, changes)


def set_convener(username, pwgs):
    """Set the working groups an account convenes: a list of PWG names,
    replacing the list held; an empty list or None clears the role. A
    person's setter, like ``set_role``."""
    if pwgs is None:
        pwgs = []
    if not isinstance(pwgs, (list, tuple)) or not all(isinstance(g, str) for g in pwgs):
        raise AuthorityError('convener must be a list of working group names')
    names = []
    for g in pwgs:
        g = g.strip()
        if g and g not in names:
            names.append(g)
    return _write(username, {CONVENER_KEY: names or None})


def convenes(record, pwgs):
    """Whether a record convenes any of the working groups ``pwgs``."""
    if not isinstance(record, dict):
        record = get_authority(record)
    held = set(record.get('convener') or ())
    return bool(held and held.intersection(pwgs or ()))


def set_pac(username, pac):
    """Grant or clear the physics analysis coordinator role."""
    return set_role(username, PAC_KEY, pac)


def set_ops(username, ops):
    """Grant or clear the operations role."""
    return set_role(username, OPS_KEY, ops)


def set_rights(username, rights):
    """Grant, restrict, or clear an account's rights. A person's setter.

    Writes the granted field and nothing else: an administrative decision
    cannot assert a GitHub fact. ``rights=None`` clears the field back to
    unset, returning the account to drawing authority from ``eic`` alone.
    """
    if rights is not None and rights not in RIGHTS_VALUES:
        raise AuthorityError(
            f"rights must be one of {', '.join(RIGHTS_VALUES)}, or null; "
            f'got {rights!r}')
    return _write(username, {'rights': rights})
