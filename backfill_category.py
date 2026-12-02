"""Backfill every text channel in a configured category. Same options as backfill_recent.py."""
from __future__ import annotations

from backfill_recent import run_cli, run_safely


def main() -> int:
    return run_cli("Backfill every text channel of a configured category to its webhook, skipping messages already delivered.")


if __name__ == "__main__": raise SystemExit(run_safely(main))
