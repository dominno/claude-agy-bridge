"""Interactive owner maintenance; match values never leave this process unredacted."""
import datetime
import getpass
import os
import json
import sys
from ..core import r5_allow, rootcheck, stage
from ..core.config import UsageError
from ..core.scan import exact_matches


def dispatch(args):
    try:
        entries = r5_allow.load(strict=True)
        if args.action == 'list':
            for i, entry in enumerate(entries, 1):
                print('%d: %s' % (i, json.dumps(entry, ensure_ascii=True)))
        elif args.action == 'remove':
            if not 1 <= args.index <= len(entries):
                raise ValueError('index out of range')
            del entries[args.index - 1]
            r5_allow.save(entries)
        else:
            if not args.reason.strip():
                raise ValueError('reason must not be empty')
            root = rootcheck.resolve_repo(args.repo)
            rootcheck.check_root(root)
            rel, bad = stage._relative(args.file, [root])
            if bad:
                raise ValueError('file must be a repository-relative safe path')
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                data, _ = stage.read_regular_file(fd, rel, 200 * 1024)
            finally:
                os.close(fd)
            matches = list(exact_matches(data))
            for rule, match in matches:
                print('%s line %d: %s' % (rule, data[:match.start()].count(b'\n') + 1,
                                         r5_allow.redact(match.group())))
            if not matches:
                return 0
            if not args.yes and input('Record these reviewed matches? [y/N] ').lower() != 'y':
                return 0
            for rule, match in matches:
                repo, path, rule, digest = r5_allow.key(r5_allow.repository(root), rel, rule, match.group())
                if (repo, path, rule, digest) not in r5_allow.keys(entries):
                    entries.append(dict(repo=repo, path=path, rule=rule, sha256=digest, reason=args.reason,
                                        added=datetime.date.today().isoformat(), by=getpass.getuser()))
            r5_allow.save(entries)
        return 0
    except (ValueError, OSError, EOFError, UsageError, stage.Refused) as exc:
        print('R5 owner-list operation refused: ' + type(exc).__name__, file=sys.stderr)
        return 1


def add_arguments(sub):
    parser = sub.add_parser('r5-allow', help='maintain owner-reviewed exact R5 exceptions')
    actions = parser.add_subparsers(dest='action', required=True)
    add = actions.add_parser('add')
    add.add_argument('-C', '--repo', required=True)
    add.add_argument('--file', required=True)
    add.add_argument('--reason', required=True)
    add.add_argument('--yes', action='store_true')
    actions.add_parser('list')
    remove = actions.add_parser('remove')
    remove.add_argument('index', type=int)
    parser.set_defaults(handler=dispatch)
