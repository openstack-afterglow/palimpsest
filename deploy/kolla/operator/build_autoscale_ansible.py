#!/usr/bin/env python3
"""Deployment-side adapter for the operator's single worker inventory host."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ansible", "inventory", "host", "playbook", "helper", "guest_config", "action", "mode"):
        parser.add_argument(name)
    parser.add_argument("rest", nargs=4, metavar=("SCRATCH_BYTES", "TMPFS_GIB", "IMAGE_GIB", "TRANSITION"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="build-autoscale-") as directory:
        receipt = Path(directory) / "receipt.json"
        variables = {
            "scaler_host": args.host,
            "scaler_guest_argv": ["python3", args.helper, args.guest_config, args.action, args.mode, *args.rest],
            "scaler_receipt_file": str(receipt),
        }
        subprocess.run(
            [args.ansible, "-i", args.inventory, args.playbook, "-e", json.dumps(variables)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        print(json.dumps(json.loads(receipt.read_bytes())))


if __name__ == "__main__":
    main()
