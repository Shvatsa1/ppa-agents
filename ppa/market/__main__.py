"""Run market commands before wave 1 has wired them into `python -m ppa`.

`python -m ppa.market fetch-rates` is the same as `python -m ppa market fetch-rates`.
"""
from __future__ import annotations

import sys

from ppa.market.cli import main

if __name__ == "__main__":
    sys.exit(main(["market", *sys.argv[1:]]))
