"""Human-facing presentation of recorded log content; no record mutations."""
import json
import math

from .log_links import field_href, subject_href
from .templatetags.swf_fmt import fmt_value

# A message this long reads as text under the action's name, not as a heading.
HEADLINE_MAX = 160

TECHNICAL_KEYS = {
    'action', 'outcome', 'verdict', 'severity', 'summary', 'narration', 'reason',
    'subject_type', 'subject_key', 'username', 'duration_ms', 'sublevel',
    'live_default', 'notify', 'registered', 'corun_page_group_id', 'title',
    'subject_label',
}
LABELS = {'noise': 'Channel noise', 'real_problems': 'Recurring problems',
          'url': 'Page', 'jeditaskid': 'Task', 'jedi_task_id': 'Task',
          'jedi_task_ids': 'PanDA tasks', 'pandaid': 'Job'}


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _label(key):
    key = str(key)
    if key not in LABELS and key.endswith('_s'):
        key = key[:-2]
    return LABELS.get(key, key.replace('_', ' ').capitalize())


def _duration(seconds):
    """A count of seconds in words: 59 s, 14 min, 2 h 5 min."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f'{seconds} s'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes} min'
    return f'{minutes // 60} h' + (f' {minutes % 60} min' if minutes % 60 else '')


def _value(value, key=''):
    """Keep mappings and lists readable without Python repr or lost values.
    ``key`` is the field's name, which says what page a value links to."""
    if isinstance(value, dict):
        return {'kind': 'mapping', 'items': [
            {'label': _label(k), 'value': _value(v, k)} for k, v in value.items()
        ]}
    if isinstance(value, list):
        plain = not any(isinstance(v, (dict, list)) for v in value)
        short = plain and all(len(str(v)) <= 40 for v in value)
        return {'kind': 'inline' if short else 'list',
                'items': [_value(v, key if plain else '') for v in value]}
    href = field_href(key, value)
    if (str(key).endswith('_s') and isinstance(value, (int, float))
            and not isinstance(value, bool) and math.isfinite(value)):
        value = _duration(value)
    elif isinstance(value, bool):
        value = 'Yes' if value else 'No'
    elif value is None:
        value = 'Not recorded'
    else:
        value = fmt_value(value)
    return {'kind': 'text', 'text': value, 'href': href}


def _is_zero(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def _composed(extra):
    """The message log_epicprod_action composes when the caller gave none:
    the action, its subject and the outcome, which says nothing in words."""
    key = extra.get('subject_key')
    subject = f"{extra.get('subject_type', '')}:{key}" if key else ''
    return ' '.join(p for p in (_text(extra.get('action')), subject,
                                _text(extra.get('outcome'))) if p)


def present_log(log, *, description='', changed=None):
    """What the record page shows (ACTION_STREAM.md, The record page).
    ``description``: the action's catalog description, the text of a record
    whose message is only the action's name. ``changed``: the table of what
    the action changed (pcs.plan_records), standing for the fields it names."""
    extra = log.extra_data if isinstance(log.extra_data, dict) else {}
    # Old interrupted cycles recorded only a signal/timeout. Explain that
    # gap without attributing them to a door from the current cache.
    if (extra.get('action') == 'storage_door_cycle'
            and extra.get('outcome') in ('error', 'timeout')
            and (extra.get('outcome') == 'timeout'
                 or _text(extra.get('reason')).startswith('killed by signal '))
            and not _text(extra.get('summary'))):
        from .panda.storage_doors import failure_context
        extra = {**failure_context('', _text(extra.get('reason')) or 'cause not recorded'),
                 **extra}
    changed = changed or {}
    summary = (_text(changed.get('summary')) or _text(extra.get('summary')) or _text(extra.get('narration'))
               or _text(log.message))
    passages = []
    seen = {' '.join(summary.split())}
    for key, label in [('reason', 'Reason'), ('narration', 'Details')]:
        text = _text(extra.get(key))
        normalized = ' '.join(text.split())
        if text and normalized not in seen and normalized.lower() not in summary.lower():
            passages.append({'label': label, 'text': text})
            seen.add(normalized)
    action = _text(extra.get('action'))
    # A record that carries its own title is shown under it, as on the live
    # screen (live_notices.board_text): what happened and to what.
    headline, text = _text(extra.get('title')), summary
    if not headline and action == 'panda_task_operation':
        # The live screen's title, its tasks named where one record has several.
        from .live_notices import board_text
        tasks = ', '.join(str(t) for t in extra.get('jedi_task_ids') or ())
        headline = board_text(summary, {**extra, 'subject_key': tasks or extra.get('subject_key')})[0]
    elif not headline and action and summary == _composed(extra):
        headline, text = _label(action), description
    elif not headline and len(summary) <= HEADLINE_MAX and '\n' not in summary:
        headline, text = summary, ''
    headline = headline or (_label(action) if action else 'Log entry')
    if text == headline:
        text = ''
    # Said once: a field the headline or the table already gives is left to
    # the recorded data below; zero counts share one line.
    said = f'{headline} {text}'.lower()
    hidden = TECHNICAL_KEYS | set(changed.get('shown') or ())
    fields, zeros = [], []
    for key, value in extra.items():
        if key in hidden or value in (None, '', [], {}) and not _is_zero(value):
            continue
        if _is_zero(value):
            zeros.append(_label(key))
        elif not (isinstance(value, str) and len(value) > 2
                  and (value.lower() in said or value == extra.get('username'))):
            fields.append({'label': _label(key), 'value': _value(value, key)})
    if zeros:
        fields.append({'label': 'Zero', 'value': _value(', '.join(zeros))})
    duration = extra.get('duration_ms')
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration):
        duration = f'{duration:g} ms' if duration < 1000 else f'{duration / 1000:g} s'
    else:
        duration = ''
    state = (_text(extra.get('verdict')) or _text(extra.get('severity'))
             or _text(extra.get('outcome')))
    return {
        'headline': headline, 'text': text,
        'kind': '' if headline == _label(action) else _label(action),
        'summary': summary, 'passages': passages, 'fields': fields,
        'changed': changed,
        'state': '' if state.lower() == 'ok' else state, 'duration': duration,
        # The subject's own name when it carries one ("Pressure front"), else
        # its type and key ("Task: 41474").
        'subject': _text(extra.get('subject_label')) or _text(extra.get('subject_key')),
        'subject_type': ('' if _text(extra.get('subject_label'))
                         else _label(extra.get('subject_type', ''))),
        'subject_href': subject_href(extra.get('subject_type'), extra.get('subject_key')),
        'username': _text(extra.get('username')),
        'raw_data': json.dumps(log.extra_data, indent=2, ensure_ascii=False, default=str),
    }
