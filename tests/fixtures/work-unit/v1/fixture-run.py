#!/usr/bin/env python3
"""Registered entry point for the offline work-unit conformance app."""

import argparse
from pathlib import Path

from sew.kernel.fixture import absolute_control_dir, fixture_main

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--controls", type=absolute_control_dir, help="shared control directory"
    )
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(fixture_main(args.bundle, args.out, args.controls))
