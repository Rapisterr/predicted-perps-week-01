#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json beside this file to the output dir.

Deterministic, no network. Output dir is $MAKEFUN_OUTPUT_DIR when set,
otherwise /output.
"""
import os
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    src = here / "PREDICTED.json"
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    (out_dir / "PREDICTED.json").write_bytes(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
