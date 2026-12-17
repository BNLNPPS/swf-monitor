#!/usr/bin/env python
"""Check the page templates' scripts.

Over swf-monitor's templates and swf-epicprod's PCS templates (both served
by the one app) or the files and directories given, each inline <script>
block is compiled by node (--check) after its Django template tags are
replaced by placeholders, and a block that does not compile is reported.
Template tags inside a script can make a valid page fail this check, so it
compares against a baseline: --baseline FILE writes the failing blocks,
--against FILE reports only blocks that fail now and did not fail in the
baseline.

Usage:
    python scripts/check_page_scripts.py --baseline /tmp/base.json
    python scripts/check_page_scripts.py --against /tmp/base.json
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PATHS = [os.path.join(ROOT, 'src'),
                 os.path.join(ROOT, '..', 'swf-epicprod', 'pcs', 'templates')]
SKIP_DIRS = {'staticfiles', 'node_modules', '__pycache__', '.git'}

SCRIPT = re.compile(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', re.S | re.I)
TAG = re.compile(r'\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}', re.S)


def templates(paths):
    for path in paths:
        if os.path.isfile(path):
            yield os.path.normpath(path)
            continue
        for base, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                if name.endswith('.html'):
                    yield os.path.normpath(os.path.join(base, name))


def neutralize(js):
    """The script with each template tag replaced by a placeholder of the
    same line count, so node's line numbers stay those of the block."""
    def repl(m):
        text = m.group(0)
        return '0' + '\n' * text.count('\n') if text.startswith('{{') \
            else '\n' * text.count('\n')
    return TAG.sub(repl, js)


def syntax_failures(path):
    text = open(path, encoding='utf-8').read()
    failures = {}
    for i, m in enumerate(SCRIPT.finditer(text)):
        js = neutralize(m.group(1))
        if not js.strip():
            continue
        start = text.count('\n', 0, m.start(1)) + 1
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as tmp:
            tmp.write(js)
        try:
            run = subprocess.run(['node', '--check', tmp.name],
                                 capture_output=True, text=True)
        finally:
            os.unlink(tmp.name)
        if run.returncode:
            detail = re.sub(re.escape(tmp.name) + r':(\d+)',
                            lambda x: f'line {start + int(x.group(1)) - 1}',
                            run.stderr.strip())
            failures[f'{path}#{i}'] = detail.splitlines()[0:5]
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('paths', nargs='*', default=DEFAULT_PATHS)
    ap.add_argument('--baseline')
    ap.add_argument('--against')
    args = ap.parse_args()

    files = sorted(set(templates(args.paths)))
    failing = {}
    for path in files:
        failing.update(syntax_failures(path))
    if args.baseline:
        with open(args.baseline, 'w') as f:
            json.dump(failing, f, indent=1)
        print(f'syntax baseline: {len(failing)} failing blocks '
              f'in {len(files)} templates -> {args.baseline}')
        return 0
    known = json.load(open(args.against)) if args.against else {}
    new = {k: v for k, v in failing.items() if k not in known}
    for key, detail in sorted(new.items()):
        print(f'SYNTAX: {key}')
        for line in detail:
            print(f'    {line}')
    print(f'syntax: {len(new)} newly failing blocks '
          f'({len(failing)} failing, {len(known)} in the baseline)')
    return 1 if new else 0


if __name__ == '__main__':
    sys.exit(main())
