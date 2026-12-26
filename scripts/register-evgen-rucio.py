#!/usr/bin/env python3
"""register-evgen-rucio.py — register one EVGEN input directory in JLab Rucio.

The production-ops agent's doer for the EVGEN inputs page's "Register in
Rucio" action (swf-epicprod docs/EPICPROD_EVGEN_INPUTS.md § Registration).
Given an EVGEN path (``/EVGEN/<class>/...``) it lists the files under it on
the JLab production door, takes each file's size and adler32 from the door
(``xrdfs query checksum`` — the server computes it; no bytes are read), and
registers them as ``epic:/EVGEN/...`` datasets at RSE ``EIC-XRD`` under the
``eicprod`` account: one dataset per directory holding files, one replica
per file with its PFN on the door, files attached to their dataset, and one
rule with no expiry holding the dataset at EIC-XRD (without a rule nothing
in Rucio protects the disk copy; the tape copy has its own rule, from a
subscription). The registration contract is the production team's reference
(eic/simulation_campaign_hepmc3 PR #100: ``scripts/calculate_checksum_xrd.sh``
and ``scripts/register_from_checksum_listing.py``). Re-running is safe:
existing datasets, replicas, attachments and rules are kept and counted, and
a dataset registered before the rule was made here gets it.

Credential: tokens from the PanDA server (swf_epicprod.jlab_auth): a storage
token scoped to the directory being registered for the door, and a rucio
token for the catalog.

No silent failures: a file whose checksum the door does not return makes the
run incomplete and nothing is registered (exit 4); a dataset whose Rucio file
list disagrees with the door listing after registration exits 7. The last
stdout line is a JSON summary the agent relays to the page and the action
stream; progress and errors go to stderr.

Usage::

    register-evgen-rucio.py --path /EVGEN/BACKGROUNDS/BEAMGAS/proton/pythia8.306-1.0/100GeV
    register-evgen-rucio.py --path ... --dry-run    # list + checksum only, no Rucio write
    register-evgen-rucio.py --path ... --events-only  # count events, record on the DIDs

Exit codes: 0 ok · 2 bad path · 3 listing failed or empty · 4 checksum
incomplete · 6 Rucio error · 7 verification mismatch.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

# The JLab production door and the filesystem root the EVGEN tree hangs
# from. DID name = door path minus XRD_BASE; PFN = door + '/' + door path
# (the '//' after the port is the xrootd absolute-path form). XRD_BASE is
# EIC-XRD's protocol prefix in Rucio, which a PFN has to carry exactly, so
# it follows the RSE and is not a setting.
XRD_DOOR = os.environ.get('EVGEN_XRD_DOOR', 'root://dtn-rucio.jlab.org:1094')
XRD_BASE = '/cache/eic/EPIC'
RUCIO_HOST = os.environ.get('JLAB_RUCIO_URL', 'https://rucio-server.jlab.org:443')
RUCIO_ACCOUNT = os.environ.get('EVGEN_RUCIO_ACCOUNT', 'eicprod')
RUCIO_SCOPE = 'epic'
RUCIO_RSE = os.environ.get('EVGEN_RUCIO_RSE', 'EIC-XRD')
CHECKSUM_WORKERS = int(os.environ.get('EVGEN_CHECKSUM_WORKERS', '4'))
LISTING_TIMEOUT = 600
CHECKSUM_TIMEOUT = 120
BATCH_SIZE = 500
PATH_OK = re.compile(r'^/EVGEN/[A-Za-z0-9._=+\-/]+$')
# Event counting (--events-only): the entry count of the HepMC3 tree, read
# from the file's tree header through the door; no event bytes move.
EVENTS_WORKERS = int(os.environ.get('EVGEN_EVENTS_WORKERS', '4'))
EVENTS_TIMEOUT = int(os.environ.get('EVGEN_EVENTS_TIMEOUT', '120'))   # per file
EVENTS_TREE = os.environ.get('EVGEN_EVENTS_TREE', 'hepmc3_tree')

EXIT_BAD_PATH, EXIT_LISTING, EXIT_CHECKSUM, EXIT_RUCIO, EXIT_VERIFY = 2, 3, 4, 6, 7
EXIT_EVENTS = 8


def _log(msg):
    print(msg, file=sys.stderr, flush=True)


class DoerError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


# -- door ---------------------------------------------------------------------

def door_credential(scope):
    """(door URL, environment, how) for xrootd work under the door path
    ``scope``: a storage token for that path
    (swf_epicprod.jlab_auth.door_access). The token is cached for the run."""
    from swf_epicprod.jlab_auth import door_access
    return door_access(XRD_DOOR, scope)


def use_door_credential(scope):
    """Put the door's credential for ``scope`` in this process's environment,
    for uproot's xrootd client, which reads it there. The environment takes
    exactly the door's: the token over the root:// PFN as it is (uproot knows
    no roots://; the client turns on TLS for the token). A proxy left beside
    the token breaks the client's TLS (the robot's copy is group-readable), so
    the robot proxy stays the PanDA sign-in under its own name."""
    _door, env, how = door_credential(scope)
    if os.environ.get('X509_USER_PROXY'):
        os.environ.setdefault('EPICPROD_PANDA_LOGIN_PROXY', os.environ['X509_USER_PROXY'])
    for key in ('XrdSecPROTOCOL', 'BEARER_TOKEN', 'X509_USER_PROXY', 'X509_CERT_DIR'):
        if env.get(key):
            os.environ[key] = env[key]
        else:
            os.environ.pop(key, None)
    _log(f'door credential: {how}')


def _xrdfs(args, scope, timeout):
    door, env, _how = door_credential(scope)
    return subprocess.run(['xrdfs', door] + args, capture_output=True,
                          text=True, timeout=timeout, env=env)


# The EVGEN input the payload reads (EPICPROD_EVGEN_INPUTS.md): only these
# files are registered. Other files beside them in a directory, such as the
# ASCII ``.hepmc`` a sample was converted from, are listed and left out.
EVGEN_SUFFIX = '.hepmc3.tree.root'
# Files set aside by the production team live in a subdirectory of this
# name, at any depth, and are never registered.
OBSOLETE_DIR = 'obsolete'


def list_files(evgen_path):
    """Every EVGEN file under the path on the door: [(door_path, bytes)],
    and the files left out: NFS silly-rename remnants (``.nfs*``), files
    that are not ``.hepmc3.tree.root``, and files under a directory named
    ``obsolete``, each counted."""
    door_path = XRD_BASE + evgen_path
    try:
        p = _xrdfs(['ls', '-l', '-R', door_path], door_path, LISTING_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DoerError(EXIT_LISTING, f'listing timed out after {LISTING_TIMEOUT}s')
    if p.returncode != 0:
        reason = (p.stderr or p.stdout).strip().splitlines()
        raise DoerError(EXIT_LISTING, 'listing failed: '
                        + (reason[-1] if reason else f'rc={p.returncode}'))
    files, skipped, other, obsolete = [], [], [], []
    for line in (p.stdout or '').splitlines():
        parts = line.split(maxsplit=6)
        if len(parts) < 7:
            continue
        flags, _owner, _group, size, _date, _time, path = parts
        if flags.startswith('d'):
            continue
        if OBSOLETE_DIR in path[len(door_path):].split('/')[:-1]:
            obsolete.append(path)
            continue
        if os.path.basename(path).startswith('.nfs'):
            skipped.append(path)
            continue
        if not path.endswith(EVGEN_SUFFIX):
            other.append(path)
            continue
        try:
            files.append((path, int(size)))
        except ValueError:
            raise DoerError(EXIT_LISTING, f'unparseable listing line: {line!r}')
    if not files:
        raise DoerError(EXIT_LISTING, f'no {EVGEN_SUFFIX} files under {door_path}'
                        + (f' ({len(other)} other files)' if other else '')
                        + (f' ({len(obsolete)} under {OBSOLETE_DIR}/)' if obsolete else ''))
    return files, skipped, other, obsolete


def checksums(files, scope):
    """adler32 per file from the door, under the door path ``scope``;
    returns ({path: adler32}, [(path, why)])."""
    def one(path):
        try:
            p = _xrdfs(['query', 'checksum', path], scope, CHECKSUM_TIMEOUT)
        except subprocess.TimeoutExpired:
            return path, None, f'timed out after {CHECKSUM_TIMEOUT}s'
        parts = (p.stdout or '').split()
        if p.returncode == 0 and len(parts) == 2 and parts[0] == 'adler32':
            return path, parts[1], ''
        why = (p.stderr or p.stdout).strip().splitlines()
        return path, None, why[-1] if why else f'rc={p.returncode}'

    ok, failed = {}, []
    with ThreadPoolExecutor(max_workers=CHECKSUM_WORKERS) as pool:
        for path, adler, why in pool.map(one, [f[0] for f in files]):
            if adler:
                ok[path] = adler
            else:
                failed.append((path, why))
    return ok, failed


# -- Rucio --------------------------------------------------------------------

def plan_datasets(files, adlers):
    """Group files into datasets: one per directory holding files, named by
    the DID convention (door path minus XRD_BASE).

    The PFN is the RSE prefix followed by the DID name, which carries its
    own leading slash: the deterministic mapping the RSE expects yields
    ``/cache/eic/EPIC//EVGEN/...``, and add_replicas refuses a PFN that
    differs from it by so much as that slash."""
    datasets = defaultdict(list)
    for door_path, size in files:
        name = door_path[len(XRD_BASE):]
        datasets[os.path.dirname(name)].append({
            'scope': RUCIO_SCOPE, 'name': name, 'bytes': size,
            'adler32': adlers[door_path] if door_path in adlers else '',
            'pfn': f'{XRD_DOOR}/{XRD_BASE}/{name}'})
    return dict(sorted(datasets.items()))


def rucio_client():
    """The Rucio client as the production account, by a token from the
    PanDA server (swf_epicprod.jlab_auth); refuses a token that maps to
    any other account."""
    from rucio.common.exception import RucioException
    from swf_epicprod.jlab_auth import rucio_client as jlab_rucio_client
    try:
        client = jlab_rucio_client(account=RUCIO_ACCOUNT, host=RUCIO_HOST)
        who = client.whoami()
    except (RucioException, RuntimeError) as e:
        raise DoerError(EXIT_RUCIO, f'Rucio auth failed: {e}')
    if who.get('account') != RUCIO_ACCOUNT:
        raise DoerError(EXIT_RUCIO, 'the token maps to account '
                        f'{who.get("account")!r}, not {RUCIO_ACCOUNT!r}')
    _log(f'JLab Rucio as {RUCIO_ACCOUNT} by token')
    return client


def count_events(datasets, scope, write=True):
    """Event count per file, read through the door as the entry count of
    the HepMC3 tree (the tree header carries it; no event bytes move), then
    recorded as Rucio's ``events`` attribute on each file DID and, once
    every file of a dataset is counted, on the dataset. Returns one record
    per dataset; a file that cannot be counted is reported by name and
    leaves its dataset's total unset — never a partial total presented as
    the whole. ``write=False`` counts and reports without touching Rucio."""
    import uproot
    from concurrent.futures import TimeoutError as FutureTimeout
    from rucio.common.exception import RucioException

    client = rucio_client() if write else None
    use_door_credential(scope)

    class _NoWrite:
        def set_metadata(self, *_args, **_kwargs):
            return True

    def _one(entry):
        if not entry['name'].endswith('.root'):
            return entry['name'], None, 'not a ROOT file'
        try:
            with uproot.open(entry['pfn']) as fh:
                if EVENTS_TREE not in fh:
                    return entry['name'], None, f'no {EVENTS_TREE} in file'
                return entry['name'], int(fh[EVENTS_TREE].num_entries), ''
        except Exception as e:                              # noqa: BLE001
            return entry['name'], None, f'{type(e).__name__}: {e}'

    client = client or _NoWrite()
    result = []
    for ds_name, entries in datasets.items():
        rec = {'did': f'{RUCIO_SCOPE}:{ds_name}', 'files': len(entries),
               'counted': 0, 'events': None, 'failed': []}
        counts = {}
        with ThreadPoolExecutor(max_workers=EVENTS_WORKERS) as pool:
            futures = {pool.submit(_one, e): e for e in entries}
            for fut, entry in futures.items():
                try:
                    name, n, why = fut.result(timeout=EVENTS_TIMEOUT)
                except FutureTimeout:
                    name, n, why = entry['name'], None, f'timed out after {EVENTS_TIMEOUT}s'
                if n is None:
                    rec['failed'].append({'file': name, 'reason': why})
                else:
                    counts[name] = n
        for name, n in counts.items():
            try:
                client.set_metadata(RUCIO_SCOPE, name, 'events', n)
                rec['counted'] += 1
            except RucioException as e:
                rec['failed'].append({'file': name, 'reason': f'set_metadata: {e}'})
        if rec['counted'] == len(entries):
            # Rucio derives a dataset's events from its files and refuses a
            # direct write on the dataset; read the derived value back and
            # hold it to the sum.
            total = sum(counts.values())
            if not write:
                rec['events'] = total
            else:
                try:
                    derived = client.get_metadata(RUCIO_SCOPE, ds_name).get('events')
                except RucioException as e:
                    derived = None
                    rec['failed'].append({'file': ds_name,
                                          'reason': f'get_metadata: {e}'})
                if derived == total:
                    rec['events'] = total
                elif derived is not None or not rec['failed']:
                    rec['failed'].append({
                        'file': ds_name,
                        'reason': f'dataset events {derived} differs from the '
                                  f'sum of its files {total}'})
        rec['failed'] = rec['failed'][:20]
        _log(f'  {rec["did"]}: {rec["counted"]}/{rec["files"]} files counted, '
             f'events {rec["events"] if rec["events"] is not None else "unset"}'
             + (f', {len(rec["failed"])} failed' if rec['failed'] else ''))
        result.append(rec)
    return result


def protect(client, ds_name):
    """Hold a registered dataset at the RSE with a rule that never expires;
    returns (rule id, state, whether it was made now).

    The files are already there, so the rule moves nothing. It must not
    expire: when a file's last rule goes, Rucio may delete the copy. A rule
    already there is kept if it has no expiry; one that expires is an error,
    since Rucio refuses a second rule beside it."""
    from rucio.common.exception import DuplicateRule, RucioException
    did = {'scope': RUCIO_SCOPE, 'name': ds_name}
    try:
        made = True
        try:
            rule_id, = client.add_replication_rule(
                [did], copies=1, rse_expression=RUCIO_RSE, grouping='DATASET',
                lifetime=None, comment='EVGEN input, kept on disk')
        except DuplicateRule:
            made = False
            lasting = [r['id'] for r in client.list_did_rules(RUCIO_SCOPE, ds_name)
                       if r['rse_expression'] == RUCIO_RSE and r['expires_at'] is None]
            if not lasting:
                raise DoerError(EXIT_RUCIO, f'{ds_name}: its rule at {RUCIO_RSE} expires')
            rule_id = lasting[0]
        return rule_id, client.get_replication_rule(rule_id)['state'], made
    except RucioException as e:
        raise DoerError(EXIT_RUCIO, f'rule at {RUCIO_RSE} for {ds_name}: {e}')


def register(datasets):
    from rucio.common.exception import (DataIdentifierAlreadyExists,
                                        DuplicateContent, FileAlreadyExists,
                                        RucioException)
    client = rucio_client()

    result = []
    for ds_name, entries in datasets.items():
        rec = {'did': f'{RUCIO_SCOPE}:{ds_name}', 'files': len(entries),
               'bytes': sum(e['bytes'] for e in entries),
               'created': False, 'replicas_new': 0, 'attached_new': 0}
        try:
            client.add_dataset(scope=RUCIO_SCOPE, name=ds_name)
            rec['created'] = True
        except DataIdentifierAlreadyExists:
            pass
        except RucioException as e:
            raise DoerError(EXIT_RUCIO, f'add_dataset {ds_name}: {e}')
        # Replicas, then attachment, in batches; a batch refused because one
        # member already exists is retried per file so the rest still land.
        for start in range(0, len(entries), BATCH_SIZE):
            batch = entries[start:start + BATCH_SIZE]
            try:
                client.add_replicas(rse=RUCIO_RSE, files=batch, ignore_availability=True)
                rec['replicas_new'] += len(batch)
            except FileAlreadyExists:
                for entry in batch:
                    try:
                        client.add_replicas(rse=RUCIO_RSE, files=[entry],
                                            ignore_availability=True)
                        rec['replicas_new'] += 1
                    except FileAlreadyExists:
                        pass
                    except RucioException as e:
                        raise DoerError(EXIT_RUCIO, f'add_replicas {entry["name"]}: {e}')
            except RucioException as e:
                raise DoerError(EXIT_RUCIO, f'add_replicas batch in {ds_name}: {e}')
        dids = [{'scope': e['scope'], 'name': e['name']} for e in entries]
        for start in range(0, len(dids), BATCH_SIZE):
            batch = dids[start:start + BATCH_SIZE]
            try:
                client.attach_dids(scope=RUCIO_SCOPE, name=ds_name, dids=batch)
                rec['attached_new'] += len(batch)
            except (DuplicateContent, FileAlreadyExists):
                for did in batch:
                    try:
                        client.attach_dids(scope=RUCIO_SCOPE, name=ds_name, dids=[did])
                        rec['attached_new'] += 1
                    except (DuplicateContent, FileAlreadyExists):
                        pass
                    except RucioException as e:
                        raise DoerError(EXIT_RUCIO, f'attach {did["name"]}: {e}')
            except RucioException as e:
                raise DoerError(EXIT_RUCIO, f'attach_dids batch to {ds_name}: {e}')
        # Verify against the catalog: every listed file is now content of
        # its dataset.
        try:
            in_rucio = {f['name'] for f in client.list_files(RUCIO_SCOPE, ds_name)}
        except RucioException as e:
            raise DoerError(EXIT_RUCIO, f'list_files {ds_name}: {e}')
        missing = [e['name'] for e in entries if e['name'] not in in_rucio]
        if missing:
            raise DoerError(EXIT_VERIFY, f'{len(missing)} of {len(entries)} files not '
                            f'in {rec["did"]} after registration, e.g. {missing[0]}')
        rec['rucio_files'] = len(in_rucio)
        rec['rule'], rec['rule_state'], rec['rule_new'] = protect(client, ds_name)
        _log(f'  {rec["did"]}: {rec["files"]} files, {rec["bytes"]} bytes, '
             f'{"created" if rec["created"] else "existed"}, '
             f'{rec["replicas_new"]} new replicas, {rec["attached_new"]} newly attached, '
             f'{rec["rucio_files"]} files in Rucio, '
             f'{"new" if rec["rule_new"] else "existing"} rule {rec["rule"]} '
             f'at {RUCIO_RSE} {rec["rule_state"]}')
        result.append(rec)
    return result


# -- main ---------------------------------------------------------------------

def main(argv):
    ap = argparse.ArgumentParser(description='Register one EVGEN directory in JLab Rucio.')
    ap.add_argument('--path', required=True, help='EVGEN path, e.g. /EVGEN/DIS/...')
    ap.add_argument('--dry-run', action='store_true',
                    help='list and checksum only; write nothing to Rucio')
    ap.add_argument('--events-only', action='store_true',
                    help='count events per file through the door and record '
                         'them on the registered DIDs; no registration')
    args = ap.parse_args(argv[1:])

    evgen_path = args.path.strip().rstrip('/')
    summary = {'ok': False, 'path': evgen_path, 'dry_run': bool(args.dry_run)}
    t0 = time.monotonic()
    try:
        if not PATH_OK.match(evgen_path) or '..' in evgen_path or '//' in evgen_path \
                or len([s for s in evgen_path.split('/') if s]) < 3:
            raise DoerError(EXIT_BAD_PATH, f'not an EVGEN path: {evgen_path!r}')
        scope = XRD_BASE + evgen_path
        summary['door_credential'] = door_credential(scope)[2]
        _log(f'door credential: {summary["door_credential"]}')

        files, skipped, other, obsolete = list_files(evgen_path)
        summary.update(files=len(files), bytes=sum(s for _, s in files),
                       skipped=len(skipped), not_evgen=len(other), obsolete=len(obsolete))
        _log(f'{len(files)} files, {summary["bytes"]} bytes under {XRD_BASE}{evgen_path}'
             + (f' ({len(skipped)} .nfs remnants skipped)' if skipped else '')
             + (f' ({len(other)} files not {EVGEN_SUFFIX} left out)' if other else '')
             + (f' ({len(obsolete)} files under {OBSOLETE_DIR}/ left out)' if obsolete else ''))

        if args.events_only:
            # The registration's second step: counts recorded on the DIDs
            # the first step registered. Checksums are not needed here.
            datasets = plan_datasets(files, defaultdict(str))
            summary['datasets'] = count_events(datasets, scope,
                                               write=not args.dry_run)
            failed_files = sum(len(d['failed']) for d in summary['datasets'])
            summary['events'] = (sum(d['events'] for d in summary['datasets'])
                                 if all(d['events'] is not None
                                        for d in summary['datasets']) else None)
            if failed_files:
                raise DoerError(EXIT_EVENTS, f'{failed_files} file(s) not counted; '
                                f'dataset totals left unset where a file is missing')
            summary['ok'] = True
            summary['seconds'] = round(time.monotonic() - t0, 1)
            print(json.dumps(summary), flush=True)
            return 0

        adlers, failed = checksums(files, scope)
        if failed:
            summary['checksum_failed'] = [{'file': f, 'reason': why} for f, why in failed[:20]]
            for f, why in failed[:20]:
                _log(f'  CHECKSUM FAILED {f}: {why}')
            raise DoerError(EXIT_CHECKSUM, f'{len(failed)} of {len(files)} checksums '
                            f'not returned by the door; nothing registered')
        _log(f'{len(adlers)} checksums from the door in {time.monotonic() - t0:.0f}s')

        datasets = plan_datasets(files, adlers)
        summary['datasets'] = [{'did': f'{RUCIO_SCOPE}:{n}', 'files': len(e),
                                'bytes': sum(x['bytes'] for x in e)}
                               for n, e in datasets.items()]
        if args.dry_run:
            for d in summary['datasets']:
                _log(f'  would register {d["did"]}: {d["files"]} files, {d["bytes"]} bytes')
            summary['ok'] = True
        else:
            summary['datasets'] = register(datasets)
            summary['ok'] = True
    except DoerError as e:
        summary['error'] = str(e)
        summary['exit_code'] = e.code
        _log(f'ERROR: {e}')
    except Exception as e:  # noqa: BLE001 — the agent needs a reason, not a trace
        summary['error'] = f'{type(e).__name__}: {e}'
        summary['exit_code'] = 1
        _log(f'ERROR: {summary["error"]}')
    summary['seconds'] = round(time.monotonic() - t0, 1)
    print(json.dumps(summary), flush=True)
    return 0 if summary['ok'] else summary['exit_code']


if __name__ == '__main__':
    sys.exit(main(sys.argv))
