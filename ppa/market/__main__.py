"""Run market commands before wave 1 has wired them into `python -m ppa`."""
from __future__ import annotations

import sys

from ppa.market.cli import main

if __name__ == "__main__":
    sys.exit(main())
