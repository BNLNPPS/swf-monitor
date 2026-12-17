#!/usr/bin/env python
"""Create a new epicprod narrative page in corun-ai from a Markdown file.

A narrative (swf-epicprod docs/EPICPROD_NARRATIVES.md) is a corun-ai page in
section epicprod.narrative whose data.name is its series identity, e.g.
campaign_26.12. This script creates the first version of a narrative that
does not yet exist; later revisions are saved from the narrative's page
(Edit), which creates corun-ai versions. The new page takes the status, tags
and data fields of an existing narrative (--like) with its own name, title
and author, so every campaign narrative carries the same metadata. One
narrative_created action is recorded.

By hand, on swf-testbed, with the production corun-ai settings:

    cd /data/wenauseic/github/swf-monitor/src
    ../../swf-testbed/.venv/bin/python ../scripts/narrative-create.py \\
        --name campaign_26.12 --title 'Campaign 26.12 Narrative' \\
        --file narrative.md --by wenaus [--like campaign_26.07] [--dry-run]
"""
import argparse
import json
import logging
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from ai.corun_client import CorunAPIError, CorunClient  # noqa: E402
from monitor_app.epicprod_logging import log_epicprod_action  # noqa: E402

SECTION = 'epicprod.narrative'
log = logging.getLogger('narrative-create')


def _by_name(pages, name):
    return next((p for p in pages
                 if (p.get('data') or {}).get('name') == name), None)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--name', required=True,
                        help='series name (data.name), e.g. campaign_26.12')
    parser.add_argument('--title', required=True, help='page title')
    parser.add_argument('--file', required=True, help='Markdown content')
    parser.add_argument('--by', required=True, help='author (username)')
    parser.add_argument('--like', default='campaign_26.07',
                        help='existing narrative whose metadata is copied')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format='%(levelname)s %(message)s')

    summary = {'name': args.name, 'dry_run': args.dry_run}
    try:
        with open(args.file, encoding='utf-8') as fh:
            content = fh.read()
        if not content.strip():
            raise ValueError(f'{args.file} is empty')
        client = CorunClient(timeout=30)
        pages = client.list_all_pages(section=SECTION)
        if _by_name(pages, args.name):
            raise ValueError(f'narrative {args.name} exists; revise it from '
                             'its page instead')
        like = _by_name(pages, args.like)
        if like is None:
            raise ValueError(f'narrative {args.like} (--like) not found')
        data = dict(like.get('data') or {})
        data.update(name=args.name, title=args.title, author=args.by)
        summary.update(title=args.title, status=like.get('status'),
                       data=data, chars=len(content))
        if args.dry_run:
            log.info('would create %s from %s (%d chars)', args.name,
                     args.file, len(content))
        else:
            page = client.create_page(
                section=SECTION, content=content, title=args.title,
                status=like.get('status') or 'published', data=data,
                tags=like.get('tags') or [])
            summary.update(group_id=page.get('group_id'),
                           version=page.get('version'))
            log_epicprod_action(
                'script', 'narrative_created',
                subject_type='narrative', subject_key=args.name,
                username=args.by, sublevel='normal', live_default=False,
                message=f'narrative {args.name} created',
                group_id=page.get('group_id'))
            log.info('created %s, group %s', args.name, page.get('group_id'))
    except (CorunAPIError, OSError, ValueError) as exc:
        log.error('%s', exc)
        if not args.dry_run:
            log_epicprod_action(
                'script', 'narrative_created', outcome='error',
                subject_type='narrative', subject_key=args.name,
                username=args.by, sublevel='normal', live_default=False,
                message=f'narrative {args.name} not created: {exc}')
        summary['error'] = str(exc)
        print(json.dumps(summary))
        return 1
    print(json.dumps(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
