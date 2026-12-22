#!/usr/bin/env python3
"""Give the message broker the host's current certificate.

ActiveMQ Artemis on pandaserver02 serves TLS (port 61612) from a PKCS12
keystore of its own, so a renewed host certificate does not reach it. On
2026-12-21 its certificate expired and it refused every new connection
for ten minutes, while the web server had served a renewed one since
October.

Run daily as root by cron (scripts/broker-certificate.cron), and by hand
after a host certificate is replaced
(docs/PRODUCTION_DEPLOYMENT.md, SSL/TLS Configuration):

    sudo /opt/swf-monitor/current/.venv/bin/python \\
        /opt/swf-monitor/current/scripts/refresh-broker-certificate.py [--check]

Nothing is done unless the host certificate is newer than the broker's.
Before the broker is touched the certificate must match its key, name this
host, be in date and verify against the agents' trust bundle, and the new
keystore must read back. The old keystore is kept beside the new one. The
broker is then restarted, since it reads its keystore at its start, and
must serve the new certificate within a minute; if it does not, the old
keystore is put back, and that certificate is not tried again until
--retry.

Exit 0: current, or replaced and served. 1: refused or failed, nothing
changed or the old keystore put back. 3 (--check only): the host
certificate is newer than the broker's.
"""
import argparse
import datetime
import fcntl
import hashlib
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ACCEPTOR = 'ssl-stomp'
SERVE_WAIT_S = 60


class Refused(Exception):
    """A reason not to go on; nothing has been changed."""


def say(text):
    print(f'{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {text}', flush=True)


def run(*command, env=None, stdin=None):
    """The command's standard output; its last error line when it fails."""
    done = subprocess.run(command, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={**os.environ, **(env or {})}, timeout=60)
    if done.returncode:
        lines = (done.stderr or done.stdout).decode(errors='replace').strip().splitlines() or ['no message']
        raise Refused(f'{command[0]} {command[1]}: {lines[-1][:200]}')
    return done.stdout


def fingerprint(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def leaf_of(text):
    """The first certificate of a PEM text."""
    found = re.search(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n?', text, re.S)
    if not found:
        raise Refused('no certificate found')
    return found.group(0)


def not_after(pem):
    line = run('openssl', 'x509', '-noout', '-enddate', stdin=pem.encode()).decode().strip()
    return datetime.datetime.strptime(line.partition('=')[2], '%b %d %H:%M:%S %Y %Z')


def keystore_settings(broker):
    """Path and password of the TLS acceptor's keystore, from broker.xml."""
    for element in ET.parse(broker / 'etc/broker.xml').iter():
        if element.tag.rpartition('}')[2] == 'acceptor' and element.get('name') == ACCEPTOR:
            options = dict(item.split('=', 1) for item in
                           re.sub(r'\s+', '', element.text.partition('?')[2]).split(';') if '=' in item)
            password = options.get('keyStorePassword', '')
            if not password or password.startswith('ENC('):
                raise Refused('the keystore password in broker.xml is missing or encoded')
            return broker / options['keyStorePath'], password
    raise Refused(f'broker.xml has no acceptor {ACCEPTOR}')


def keystore_leaf(path, password):
    return leaf_of(run('openssl', 'pkcs12', '-in', str(path), '-nokeys', '-clcerts', '-passin', 'env:KS',
                       env={'KS': password}).decode())


def keystore_alias(path, password):
    text = run('openssl', 'pkcs12', '-in', str(path), '-nokeys', '-clcerts', '-passin', 'env:KS',
               env={'KS': password}).decode()
    found = re.search(r'friendlyName: (.+)', text)
    return found.group(1).strip() if found else 'broker'


def served(host, port):
    """The fingerprint the broker serves, or None while it does not answer."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=5) as raw, \
                context.wrap_socket(raw, server_hostname=host) as tls:
            return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
    except OSError:
        return None


def wait_until_served(host, port, wanted, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if served(host, port) == wanted:
            return True
        time.sleep(1)
    return False


def check_host_certificate(args, pem):
    if not_after(pem) <= datetime.datetime.utcnow():
        raise Refused(f'the host certificate {args.cert} has expired')
    if run('openssl', 'x509', '-noout', '-pubkey', stdin=pem.encode()) != \
            run('openssl', 'pkey', '-in', str(args.key), '-pubout'):
        raise Refused(f'{args.key} is not the key of {args.cert}')
    run('openssl', 'verify', '-CAfile', str(args.trust), '-untrusted', str(args.chain),
        '-verify_hostname', args.host, str(args.cert))


def build(args, path, password, alias, pem):
    """A new keystore beside the old one, read back, with its owner and mode."""
    handle, name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    os.close(handle)
    new = Path(name)
    try:
        run('openssl', 'pkcs12', '-export', '-in', str(args.cert), '-inkey', str(args.key),
            '-certfile', str(args.chain), '-name', alias, '-out', str(new), '-passout', 'env:KS',
            env={'KS': password})
        if fingerprint(keystore_leaf(new, password)) != fingerprint(pem):
            raise Refused('the new keystore does not read back as the host certificate')
        old = path.stat()
        os.chown(new, old.st_uid, old.st_gid)
        os.chmod(new, 0o600)
    except BaseException:
        new.unlink()
        raise
    return new


def restart(args):
    """Restart the broker. A failed or hung command is reported, never raised:
    what the broker serves afterwards decides whether to go back."""
    try:
        done = subprocess.run(shlex.split(args.restart_command), stdin=subprocess.DEVNULL, timeout=120)
        if done.returncode:
            say(f'the restart command returned {done.returncode}')
    except (OSError, subprocess.TimeoutExpired) as exc:
        say(f'the restart command failed: {exc}')


def refresh(args):
    path, password = keystore_settings(args.broker)
    pem = leaf_of(Path(args.cert).read_text())
    held = keystore_leaf(path, password)
    wanted, ends, held_ends = fingerprint(pem), not_after(pem), not_after(held)
    if wanted == fingerprint(held):
        if args.check or served(args.host, args.port) in (wanted, None):
            say(f'current: the broker holds the host certificate, valid to {ends:%Y-%m-%d}')
            return 0
        say('the broker holds the host certificate but serves another; restarting it')
        restart(args)
        if wait_until_served(args.host, args.port, wanted, args.wait):
            say(f'served: valid to {ends:%Y-%m-%d}')
            return 0
        say('FAILED: the broker does not serve the certificate it holds')
        return 1
    if ends <= held_ends:
        say(f'left as it is: the host certificate (to {ends:%Y-%m-%d}) is not newer '
            f"than the broker's (to {held_ends:%Y-%m-%d})")
        return 0
    if args.check:
        say(f'behind: the host certificate is valid to {ends:%Y-%m-%d}, the broker\'s to {held_ends:%Y-%m-%d}')
        return 3

    refused = path.with_name(path.name + '.refused')
    if refused.exists() and refused.read_text().strip() == wanted and not args.retry:
        raise Refused(f'this certificate failed before ({refused}); run by hand with --retry')
    check_host_certificate(args, pem)
    new = build(args, path, password, keystore_alias(path, password), pem)
    backup = path.with_name(f'{path.name}-backup-{datetime.datetime.now():%Y-%m-%d-%H%M%S}')
    shutil.copy2(path, backup)
    os.chown(backup, path.stat().st_uid, path.stat().st_gid)
    before = served(args.host, args.port)
    os.replace(new, path)
    say(f'replaced the keystore (old one: {backup}); restarting the broker')
    restart(args)
    if wait_until_served(args.host, args.port, wanted, args.wait):
        if refused.exists():
            refused.unlink()
        say(f'served: valid to {ends:%Y-%m-%d}, before {held_ends:%Y-%m-%d}')
        return 0
    say('FAILED: the broker does not serve the new certificate; putting the old keystore back')
    os.replace(path, path.with_name(path.name + '.failed'))
    shutil.copy2(backup, path)
    os.chown(path, backup.stat().st_uid, backup.stat().st_gid)
    refused.write_text(wanted + '\n')
    restart(args)
    back = before is not None and wait_until_served(args.host, args.port, before, args.wait)
    say('the broker serves the old certificate again' if back
        else 'the broker does not serve the old certificate either: it needs a person')
    return 1


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--check', action='store_true', help='report only')
    p.add_argument('--retry', action='store_true', help='try a certificate that failed before')
    p.add_argument('--broker', type=Path, default=Path('/var/lib/swfbroker'))
    p.add_argument('--cert', default='/etc/grid-security/hostcert.pem')
    p.add_argument('--key', default='/etc/grid-security/hostkey.pem')
    p.add_argument('--chain', default='/etc/letsencrypt/live/pandaserver02.sdcc.bnl.gov/chain.pem')
    p.add_argument('--trust', default=str(Path(__file__).resolve().parent.parent / 'full-chain.pem'))
    p.add_argument('--host', default='pandaserver02.sdcc.bnl.gov')
    p.add_argument('--port', type=int, default=61612)
    p.add_argument('--restart-command', default='systemctl restart artemis')
    p.add_argument('--wait', type=int, default=SERVE_WAIT_S, help='seconds to wait for the certificate')
    args = p.parse_args()
    os.umask(0o077)
    try:
        # The directory itself is the lock, so no lock file is left anywhere.
        lock = os.open(args.broker / 'etc', os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return refresh(args)
    except BlockingIOError:
        say('another run is in progress')
        return 1
    except (Refused, OSError, KeyError, ValueError, ET.ParseError, subprocess.TimeoutExpired) as exc:
        say(f'REFUSED, nothing changed: {exc}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
