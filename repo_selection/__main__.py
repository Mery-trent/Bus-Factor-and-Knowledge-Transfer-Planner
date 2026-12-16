"""Discover, screen, freeze and collect public repository cohorts."""
import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name, description in (
        ('screen', 'Screen explicit candidates with the established eligibility criteria'),
        ('collect', 'Collect a frozen selection'),
        ('expand', 'Discover/screen/freeze/collect/repair the expanded cohort'),
    ):
        commands.add_parser(name, help=description, add_help=False)
    args, remaining = parser.parse_known_args(argv)
    if args.command == 'collect':
        from repo_selection.collection import main as handler
    else:
        from repo_selection.selection import main as handler, expand_main
        if args.command == 'expand':
            handler = expand_main
    previous = sys.argv
    try:
        sys.argv = [previous[0], *remaining]
        return handler()
    finally:
        sys.argv = previous


if __name__ == '__main__':
    raise SystemExit(main())
