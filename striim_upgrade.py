#!/usr/bin/env python3
"""Launcher: sudo python3 striim_upgrade.py --help"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from striim_upgrader.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
