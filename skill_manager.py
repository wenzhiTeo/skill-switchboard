#!/usr/bin/env python3
"""
Skill Manager v2 — Multi-Project, Multi-Worktree, Multi-Agent Skill Sync
(.codebuddy, .claude, .cursor, .gemini, etc.)

Usage:
    python3 ~/.codebuddy/bin/skill_manager.py [port]          # Launch Web UI
    python3 ~/.codebuddy/bin/skill_manager.py status          # Terminal status matrix
    python3 ~/.codebuddy/bin/skill_manager.py doctor          # Health & drift audit
    python3 ~/.codebuddy/bin/skill_manager.py sync-tools ...  # Cross-tool sync
    python3 ~/.codebuddy/bin/skill_manager.py sync-wt ...     # Repo <-> Worktrees sync
    python3 ~/.codebuddy/bin/skill_manager.py sync-rules ...  # Run declarative sync rules

Zero external dependencies — pure Python 3 standard library.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Resolve symlink (e.g. ~/.codebuddy/bin/skill_manager.py -> this file) before importing package
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from skillmgr.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(base_dir=_ROOT))
