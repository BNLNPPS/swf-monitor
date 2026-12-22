"""scripts/refresh-broker-certificate.py against a throwaway broker: a TLS
server that, like Artemis, reads its PKCS12 keystore only when it starts."""
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts/refresh-broker-certificate.py'
PASSWORD = 'throwaway'
SERVER = '''
import os, socket, ssl, subprocess, sys
root, port = sys.argv[1], int(sys.argv[2])
pem = subprocess.run(['openssl', 'pkcs12', '-in', root + '/etc/broker.ks', '-nodes', '-passin', 'pass:throwaway'],
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
if os.path.exists(root + '/refuse-new') and b'friendlyName' in pem and \\
        open(root + '/etc/broker.ks', 'rb').read() != open(root + '/first.ks', 'rb').read():
    sys.exit(1)
open(root + '/served.pem', 'wb').write(pem)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(root + '/served.pem')
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('127.0.0.1', port)); s.listen(5)
while True:
    c, _ = s.accept()
    try:
        ctx.wrap_socket(c, server_side=True).close()
    except OSError:
        pass
'''
RESTART = '''#!/bin/bash
[ -f {root}/pid ] && kill "$(cat {root}/pid)" 2>/dev/null
sleep 0.2
{python} {root}/server.py {root} {port} >/dev/null 2>&1 &
echo $! > {root}/pid
echo restart >> {root}/restarts
'''


def openssl(*args):
    subprocess.run(['openssl', *map(str, args)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


class Broker:
    def __init__(self, root):
        self.root = root
        (root / 'etc').mkdir()
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', 900, '-subj', '/CN=Test CA',
                '-keyout', root / 'ca.key', '-out', root / 'ca.pem')
        self.certificate('old', 30)
        self.certificate('new', 300)
        openssl('pkcs12', '-export', '-in', root / 'old.pem', '-inkey', root / 'old.key', '-certfile',
                root / 'ca.pem', '-name', 'broker', '-out', root / 'etc/broker.ks', '-passout', f'pass:{PASSWORD}')
        shutil.copy(root / 'etc/broker.ks', root / 'first.ks')
        (root / 'etc/broker.xml').write_text(
            '<configuration xmlns="urn:activemq"><core xmlns="urn:activemq:core"><acceptors>'
            '<acceptor name="artemis">tcp://0.0.0.0:61616?protocols=CORE</acceptor>'
            f'<acceptor name="ssl-stomp">tcp://0.0.0.0:{self.port}?sslEnabled=true;\n keyStorePath=etc/broker.ks;'
            f'\n keyStorePassword={PASSWORD};\n needClientAuth=false</acceptor></acceptors></core></configuration>')
        (root / 'server.py').write_text(SERVER)
        (root / 'restart.sh').write_text(RESTART.format(root=root, python=sys.executable, port=self.port))
        (root / 'restart.sh').chmod(0o755)
        subprocess.run([root / 'restart.sh'], check=True)
        (root / 'restarts').write_text('')
        for _ in range(100):
            if self.serves('old'):
                return
            time.sleep(0.1)
        raise RuntimeError('the throwaway broker did not start')

    def certificate(self, name, days, host='localhost'):
        r = self.root
        (r / f'{name}.ext').write_text(f'subjectAltName=DNS:{host}\n')
        openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', f'/CN={host}',
                '-keyout', r / f'{name}.key', '-out', r / f'{name}.csr')
        openssl('x509', '-req', '-in', r / f'{name}.csr', '-CA', r / 'ca.pem', '-CAkey', r / 'ca.key',
                '-CAcreateserial', '-days', days, '-extfile', r / f'{name}.ext', '-out', r / f'{name}.pem')

    def serves(self, name):
        out = subprocess.run(['openssl', 's_client', '-connect', f'127.0.0.1:{self.port}'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        body = (self.root / f'{name}.pem').read_text().split('-----')[2].strip()
        return body in out.decode()

    def refresh(self, *extra, cert='new', key=None, restart=None):
        r = self.root
        done = subprocess.run(
            [sys.executable, SCRIPT, '--broker', r, '--cert', r / f'{cert}.pem', '--key', r / f'{key or cert}.key',
             '--chain', r / 'ca.pem', '--trust', r / 'ca.pem', '--host', 'localhost', '--port', str(self.port),
             '--restart-command', restart or str(r / 'restart.sh'), '--wait', '4', *extra],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return done.returncode, done.stdout.decode()

    def restarts(self):
        return (self.root / 'restarts').read_text().count('restart')

    def untouched(self):
        return (self.root / 'etc/broker.ks').read_bytes() == (self.root / 'first.ks').read_bytes() \
            and sorted(p.name for p in (self.root / 'etc').iterdir()) == ['broker.ks', 'broker.xml'] \
            and self.restarts() == 0 and self.serves('old')


@pytest.fixture
def broker(tmp_path):
    b = Broker(tmp_path)
    yield b
    try:
        os.kill(int((tmp_path / 'pid').read_text()), signal.SIGTERM)
    except ProcessLookupError:
        pass


def test_newer_certificate_is_served_and_the_next_run_does_nothing(broker):
    assert broker.refresh('--check')[0] == 3 and broker.untouched()
    code, out = broker.refresh()
    assert code == 0 and broker.serves('new') and broker.restarts() == 1, out
    keystore = broker.root / 'etc/broker.ks'
    assert keystore.stat().st_mode & 0o777 == 0o600
    backups = list((broker.root / 'etc').glob('broker.ks-backup-*'))
    assert [b.read_bytes() for b in backups] == [(broker.root / 'first.ks').read_bytes()]
    if shutil.which('keytool'):
        listed = subprocess.run(['keytool', '-list', '-v', '-keystore', keystore, '-storepass', PASSWORD],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
        assert 'PrivateKeyEntry' in listed and 'Alias name: broker' in listed and 'chain length: 2' in listed, listed
    code, out = broker.refresh()
    assert code == 0 and out.count('current') == 1 and broker.restarts() == 1, out


def test_older_certificate_is_left(broker):
    broker.certificate('older', 10)
    code, out = broker.refresh(cert='older')
    assert code == 0 and 'not newer' in out and broker.untouched(), out


def test_wrong_key_wrong_host_and_unknown_issuer_are_refused(broker):
    code, out = broker.refresh(key='old')
    assert code == 1 and 'is not the key' in out and broker.untouched(), out
    broker.certificate('other', 300, host='other.example.org')
    code, out = broker.refresh(cert='other')
    assert code == 1 and 'REFUSED' in out and broker.untouched(), out
    openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', 300, '-subj', '/CN=localhost',
            '-keyout', broker.root / 'self.key', '-out', broker.root / 'self.pem')
    code, out = broker.refresh(cert='self')
    assert code == 1 and 'REFUSED' in out and broker.untouched(), out


def test_a_certificate_the_broker_cannot_serve_is_taken_back(broker):
    (broker.root / 'refuse-new').touch()
    code, out = broker.refresh()
    assert code == 1 and 'serves the old certificate again' in out and broker.serves('old'), out
    assert (broker.root / 'etc/broker.ks').read_bytes() == (broker.root / 'first.ks').read_bytes()
    restarts = broker.restarts()
    code, out = broker.refresh()
    assert code == 1 and '--retry' in out and broker.restarts() == restarts, out
    (broker.root / 'refuse-new').unlink()
    code, out = broker.refresh('--retry')
    assert code == 0 and broker.serves('new') and not (broker.root / 'etc/broker.ks.refused').exists(), out


def test_a_failed_restart_is_never_called_unchanged(broker):
    code, out = broker.refresh(restart='/nonexistent/restart')
    assert code == 1 and 'nothing changed' not in out and 'serves the old certificate again' in out, out
    assert (broker.root / 'etc/broker.ks').read_bytes() == (broker.root / 'first.ks').read_bytes()
