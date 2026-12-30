"""The write call of the operations agent's doers to the monitor's REST API."""
import json
import urllib.parse
import urllib.request


def post_json(base, path, query, body, token, owner='', timeout=30):
    """POST ``body`` as JSON and return the answer's text.

    The caller is the token's person. ``owner``, the task's owner, is named
    only without a token, over the localhost tunnel: a request that names a
    person is judged by that person's standing, and an owner who has left or
    is deactivated would leave a submitted task without a record
    (docs/AUTHORITY.md, Deactivated accounts)."""
    url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST')
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', f'Token {token}')
    elif owner:
        req.add_header('X-Remote-User', owner)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()
