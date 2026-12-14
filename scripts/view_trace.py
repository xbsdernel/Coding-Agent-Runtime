#!/usr/bin/env python3
"""Render a JSONL trace as a Markdown step/context report (ISS-027)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codeagent.viewer import load_trace, render_markdown  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Render a JSONL trace as Markdown")
    parser.add_argument("--trace", required=True, help="Path to the JSONL trace file")
    parser.add_argument("--output", default="", help="Write Markdown here (default: stdout)")
    args = parser.parse_args()
    markdown = render_markdown(load_trace(args.trace))
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(markdown, encoding="utf-8")
        print(f"Trace report written to {args.output}")
    else:
        print(markdown, end="")


if __name__ == "__main__":
    main()
