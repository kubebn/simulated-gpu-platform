import argparse
import sys

from lab import cache, checks, ci, cluster, experiment
from lab.scenario import LabError, parse_module_list


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lab")
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="create the kind cluster and install the scenario")
    up.add_argument("scenario")
    up.add_argument(
        "--without",
        type=parse_module_list,
        default=(),
        help="comma-separated modules to switch off",
    )
    down = commands.add_parser("down", help="delete the kind cluster")
    down.add_argument("scenario")
    commands.add_parser("clean-cache", help="delete the local image cache and its data")
    check = commands.add_parser("check", help="run a check against the running lab cluster")
    check.add_argument("name", choices=sorted(checks.CHECKS))
    exp = commands.add_parser("exp", help="run experiments against the running lab cluster")
    exp.add_argument("ids", nargs="+", help="experiment ids, like 01")
    commands.add_parser("ci", help="run the whole test from a clean state, then tear down")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "up":
            cluster.up(args.scenario, args.without)
        elif args.command == "down":
            cluster.down(args.scenario)
        elif args.command == "clean-cache":
            cache.remove()
        elif args.command == "ci":
            if not ci.run():
                return 1
        elif args.command == "exp":
            if not experiment.run_experiments(args.ids):
                return 1
        elif not checks.run(args.name):
            return 1
    except LabError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
