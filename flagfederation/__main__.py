"""Command-line adapter for the domain stores."""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

from . import GROUPS, open_store
from .journal import RuleError


def main():
    parser = argparse.ArgumentParser(description=__package__)
    parser.add_argument('--db', required=True, help='Path to a local SQLite database')
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('apply', *GROUPS):
        command = actions.add_parser(action, help='Apply JSONL commands in input order')
        command.add_argument('input', type=Path)
    for action in ('demo', 'audit', 'state'):
        actions.add_parser(action)
    args = parser.parse_args()
    try:
        with closing(open_store(args.db)) as store:
            if args.action == 'demo':
                result = store.load(Path(__file__).parent / 'fixtures' / 'demo.jsonl')
            elif args.action == 'audit':
                result = store.audit()
            elif args.action == 'state':
                result = store.read_state()
            else:
                result = store.load(args.input, GROUPS.get(args.action))
    except (RuleError, OSError) as exc:
        print(f'{getattr(exc, "code", "io_error")}: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2))
    return int(args.action == 'audit' and not result['verified'])


if __name__ == '__main__':
    sys.exit(main())
