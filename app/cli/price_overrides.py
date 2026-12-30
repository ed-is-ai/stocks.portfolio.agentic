"""CLI: keep the past-price overrides and their history in Git.

Usage::

    uv run python -m app.cli.price_overrides export
    uv run python -m app.cli.price_overrides restore

``export`` writes every override, decision and audit line to
``config/price_overrides.json``, one per line so Git shows what changed.
``restore`` loads that file into a database that has none.
"""

import argparse
import json
from pathlib import Path

from app.core.config import ROOT_DIR
from app.repositories.price_checks_repo import PriceChecksRepository
from app.services.price_checks import open_repository

EXPORT = ROOT_DIR / "config" / "price_overrides.json"


def export(repo: PriceChecksRepository, path: Path) -> int:
    """Write the export and return how many overrides it holds."""
    saved = repo.export()
    tables = (
        f"{json.dumps(name)}: [\n"
        + ",\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
        + "\n]"
        for name, rows in saved.items()
    )
    path.write_text("{\n" + ",\n".join(tables) + "\n}\n", encoding="utf-8")
    return len(saved["price_overrides"])


def restore(repo: PriceChecksRepository, path: Path) -> int:
    """Load an export and return how many overrides it held."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    repo.restore(saved)
    return len(saved["price_overrides"])


def main() -> None:
    """Export or restore, and say how many overrides there were."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=("export", "restore"))
    parser.add_argument("path", type=Path, nargs="?", default=EXPORT)
    args = parser.parse_args()
    act = export if args.action == "export" else restore
    try:
        count = act(open_repository(), args.path)
    except (OSError, ValueError) as problem:
        raise SystemExit(f"Nothing was changed: {problem}") from problem
    print(f"{args.action}: {count} overrides, {args.path}")


if __name__ == "__main__":
    main()
