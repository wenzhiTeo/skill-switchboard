#!/usr/bin/env python3
"""Run the restore CLI from a checkout: `python3 skill_restore.py --help` (code in skillmgr/restore_cli.py)."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from skillmgr.restore_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(checkout_dir=_ROOT))
