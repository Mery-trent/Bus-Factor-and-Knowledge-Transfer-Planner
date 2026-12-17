"""Run the latest non-LLM RepoAtlas comparison using its frozen implementations."""
import argparse


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare = commands.add_parser('prepare', help='Prepare local historical file evidence; no network collection')
    prepare.add_argument('--workers', type=int, choices=range(1, 5), default=2)
    commands.add_parser('run', help='Score the frozen model, comparators, and declared variants locally')
    commands.add_parser('report', help='Regenerate report and figures from existing results')
    commands.add_parser('audit', help='Verify newest code, raw inputs, predictions, tables, and report locally')
    commands.add_parser('reviews', help='Recover public review evidence; may contact GitHub')
    args = parser.parse_args(argv)
    if args.command == 'reviews':
        from evaluation.bus_factor.knowledge import recover_reviews
        recover_reviews()
        return
    if args.command == 'report':
        from evaluation.bus_factor.knowledge import report
        print(report())
        return
    if args.command == 'audit':
        from evaluation.bus_factor.audit import audit
        audit()
        return
    from evaluation.bus_factor import knowledge
    if args.command == 'prepare':
        knowledge.prepare(args.workers)
    elif args.command == 'run':
        knowledge.run()


if __name__ == '__main__':
    main()
