# /// script
# requires-python = ">=3.11"
# dependencies = ["requests>=2.31", "keyring>=24", "openpyxl>=3.1"]
# ///
"""Starts ic with the exact library versions, checked by hash, in ic.py.lock.
To update them: uv --no-config lock --script scripts/ic.py --upgrade --exclude-newer <two weeks ago>, then run the checks."""
import sys

from iclib.cli import main

sys.exit(main())
