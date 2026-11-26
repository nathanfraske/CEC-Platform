#!/usr/bin/env python3
"""Run the CEC registered-board bulk editor and its independent receivers."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cec_campaign.cli import main

if __name__ == "__main__":
    main()
