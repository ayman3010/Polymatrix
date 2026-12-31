#!/usr/bin/env python3
"""Build the Bitcoin five-minute research dataset from a direct script command."""

from pathlib import Path
import sys


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from research.btc_event_aligned.__main__ import main as build_main
    build_main()


if __name__ == "__main__":
    main()
