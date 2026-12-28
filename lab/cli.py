import argparse
import sys

from lab import cache, checks, cluster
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
        elif not checks.run(args.name):
            return 1
    except LabError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
