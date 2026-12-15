"""Точка входа отдельного процесса: python -m prime.investigator --incident <id>."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prime.investigator", description="Агент-расследователь по инциденту")
    parser.add_argument("--incident", type=int, required=True, help="id инцидента в data/prime.db")
    parser.add_argument("--config", default="config.toml", help="путь к config.toml")
    args = parser.parse_args(argv)
    print(f"Расследование инцидента {args.incident}: агент ещё не реализован", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
