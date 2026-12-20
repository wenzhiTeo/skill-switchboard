#!/usr/bin/env python3
"""
skill_restore.py — Standalone Escape-Hatch & Project-Level Recovery CLI

Supports TWO independent safety nets whenever centralizing skills into `~/.skills/`:
  1. `materialize`: Detach symlinks & `skills.json` mounts in-place into standalone physical folders
     containing the LATEST skill files (supports single project, `global`, or `all`).
  2. `backup` / `restore`: Create or restore full point-in-time backup bundles (each bundle also
     contains its own zero-dependency `restore_here.py`).

Examples:
    # Preview converting `my-app` (+ its worktrees) back into standalone real folders
    python3 skill_restore.py materialize --target my-app
    python3 skill_restore.py materialize --target my-app --apply

    # Detach ALL Global + Project directories back to standalone physical folders
    python3 skill_restore.py materialize --target all --apply

    # Create a full backup bundle before reorganizing
    python3 skill_restore.py backup --label before-cleanup

    # List backup bundles & restore a single project from a bundle
    python3 skill_restore.py list
    python3 skill_restore.py restore <bundle_id> --target my-app --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from skillmgr.config import ConfigStore  # noqa: E402
from skillmgr.restore import (  # noqa: E402
    create_full_backup_bundle,
    list_backup_bundles,
    materialize_target,
    restore_from_bundle,
)


def main(argv: list[str] | None = None, base_dir: Path | str | None = None) -> int:
    ap = argparse.ArgumentParser(prog="skill_restore.py", description="Project-level & Global Skill Recovery / Detach CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp_mat = sub.add_parser("materialize", help="Replace symlinks & skills.json mounts with standalone real directories")
    sp_mat.add_argument("--target", "-t", default="all", help="'all', 'global', repo name (e.g. my-app), or worktree id")
    sp_mat.add_argument("--apply", action="store_true", help="Execute changes (default is dry-run preview)")
    sp_mat.add_argument("--json", action="store_true")

    sp_bak = sub.add_parser("backup", help="Create a full physical backup bundle (includes standalone restore_here.py)")
    sp_bak.add_argument("--label", "-l", default="manual-backup")
    sp_bak.add_argument("--json", action="store_true")

    sp_ls = sub.add_parser("list", help="List available full backup bundles")
    sp_ls.add_argument("--json", action="store_true")

    sp_res = sub.add_parser("restore", help="Restore Global or a specific project from a backup bundle")
    sp_res.add_argument("bundle_id")
    sp_res.add_argument("--target", "-t", default="all", help="'all', 'global', repo name, or workspace id")
    sp_res.add_argument("--apply", action="store_true", help="Execute restore (default is dry-run preview)")
    sp_res.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    store = ConfigStore(base_dir or _ROOT)

    if args.cmd == "materialize":
        res = materialize_target(store, target=args.target, dry_run=not args.apply)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if "error" not in res else 1
        if "error" in res:
            print(f"ERROR: {res['error']}", file=sys.stderr)
            return 1
        tag = "[DRY-RUN]" if res["dry_run"] else "[MATERIALIZED]"
        print(f"{tag} target={res['target']} actionable={res['actionable_count']}")
        for r in res["results"]:
            print(f"  - [{r['action']}] {r.get('workspace', '')}:{r.get('tool', '')} -> {r['target_path']}")
        if res["dry_run"] and res["actionable_count"] > 0:
            print("\nRe-run with --apply to convert into standalone physical directories.")
        return 0

    if args.cmd == "backup":
        res = create_full_backup_bundle(store, label=args.label)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"Created backup bundle: {res['id']} ({res['item_count']} items)")
            print(f"Standalone restore script: python3 \"{res['restore_script']}\" --list")
        return 0

    if args.cmd == "list":
        bundles = list_backup_bundles(store)
        if args.json:
            print(json.dumps(bundles, ensure_ascii=False, indent=2))
            return 0
        if not bundles:
            print("No full backup bundles yet. Run `python3 skill_restore.py backup` to create one.")
            return 0
        for b in bundles:
            print(f"{b['id']}  {b['created_at']}  ({b['item_count']} items)  scopes={','.join(b['scopes'])}  label={b['label']}")
            print(f"  standalone: python3 \"{b['restore_script']}\" --list")
        return 0

    if args.cmd == "restore":
        res = restore_from_bundle(store, bundle_id=args.bundle_id, target=args.target, dry_run=not args.apply)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if "error" not in res else 1
        if "error" in res:
            print(f"ERROR: {res['error']}", file=sys.stderr)
            return 1
        tag = "[DRY-RUN]" if res["dry_run"] else "[RESTORED]"
        print(f"{tag} bundle={res['bundle_id']} target={res['target']} items={res['actionable_count']}")
        for r in res["results"]:
            print(f"  - [{r['kind']}] ({r['workspace']}:{r['tool']}) {r['original_path']}")
        if res["dry_run"]:
            print("\nRe-run with --apply to execute restore.")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
