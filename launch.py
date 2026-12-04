"""Manager launcher API 1. Keep the existing standalone demo.py CLI separate."""
import asyncio
import logging
from pathlib import Path
import sys

# Release assets carry the two pure-Python dependencies missing from Manager.
vendor = Path(__file__).resolve().parent / "vendor"
if vendor.is_dir():
    sys.path.insert(0, str(vendor))

from demo import run
from argparse import Namespace

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(asyncio.run(run(Namespace(check=False, port=0, no_browser=True), managed=True)))
