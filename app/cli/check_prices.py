"""CLI: check the backtests' past prices for faults.

Usage::

    uv run python -m app.cli.check_prices

The Data Quality screen starts the same run (with ``--claimed``) and shows
what it finds. Stored prices are only read.
"""

import argparse
import os
from collections import Counter

from app.services.price_checks import open_repository, run_checks


def main() -> None:
    """Run the checks once at low priority and print the counts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claimed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if hasattr(os, "nice"):
        os.nice(10)
    repo = open_repository()
    if not args.claimed and not repo.claim_run():
        raise SystemExit("A price check is already running.")
    run_checks(repo)
    counts = Counter(f.kind for f in repo.findings())
    print(", ".join(f"{kind} {n}" for kind, n in sorted(counts.items())) or "none")
    run = repo.run()
    if run is not None and run.partial:
        print(f"Note: {run.error}")
    elif run is not None and run.error:
        raise SystemExit(f"Not finished: {run.error}")


if __name__ == "__main__":
    main()
