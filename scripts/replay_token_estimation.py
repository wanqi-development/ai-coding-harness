"""Compare the frozen predictions in Worker token shadow logs."""

import argparse
import gzip
import json
from pathlib import Path

from ai_coding_harness.agent.tokens.replay import replay


def _lines(paths):
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as source:
            yield from source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path, nargs="+")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--real-worker-logs", action="store_true", help="Only for confirmed real Worker logs"
    )
    parser.add_argument("--route", action="append", help="Only approve these route keys")
    args = parser.parse_args()
    report = replay(
        _lines(args.logs),
        real_samples=args.real_worker_logs,
        route_filter=set(args.route) if args.route else None,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")


if __name__ == "__main__":
    main()
