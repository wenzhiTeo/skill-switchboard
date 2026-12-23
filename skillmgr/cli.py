"""CLI interface + Web UI launcher for Skill Switchboard."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from .config import ConfigStore, DEFAULT_PORT, open_store
from .doctor import run_doctor
from .scanner import get_global_audit_payload, scan_all
from .server import create_server
from .sync import (
    BackupManager,
    clean_broken_symlinks,
    normalize_skill_naming,
    run_sync_rules,
    sync_cross_tools,
    sync_repo_merge_newest,
    sync_repo_worktrees,
)


def _print_ops_result(res: dict[str, Any], as_json: bool = False) -> int:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok", True) and "error" not in res else 1
    if "error" in res:
        print(f"ERROR: {res['error']}", file=sys.stderr)
        return 1

    mode_tag = "[DRY-RUN]" if res.get("dry_run") else "[APPLIED]"
    print(f"{mode_tag} actionable={res.get('actionable_count', 0)} skipped={res.get('skipped_count', 0)}", end="")
    if res.get("snapshot_id"):
        print(f" snapshot={res['snapshot_id']}")
    else:
        print()

    for r in res.get("results", []):
        if r.get("action") == "skip":
            continue
        status = r.get("status") or r.get("action")
        src = f"{r['source']} -> " if r.get("source") else ""
        warn = f"  [WARN: {r['warning']}]" if r.get("warning") else ""
        err = f"  [ERR: {r['error']}]" if r.get("error") else ""
        print(f"  - [{status}] {r.get('skill', '')} | {src}{r.get('target', '')} ({r.get('reason', '')}){warn}{err}")

    if res.get("dry_run") and res.get("actionable_count", 0) > 0:
        print("\nRun again with --apply to execute (automatic backup snapshot will be created).")
    return 0 if res.get("ok", True) else 1


def _cmd_status(store: ConfigStore, args: argparse.Namespace) -> int:
    scan = scan_all(store, include_content=False)
    doc = run_doctor(store, scan_data=scan)
    if args.json:
        out = {k: v for k, v in scan.items() if not k.startswith("_")}
        out["doctor"] = doc
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    s = scan["summary"]
    tools = scan["tools"]
    tool_ids = [t["id"] for t in tools]
    print(f"Skill Switchboard — Primary tool: {scan['primary_tool']}")
    print(
        f"Workspaces: {s['total_workspaces']} (Repos: {s['total_repos']}, Worktrees: {s['total_worktrees']}) | "
        f"Skills: {s['total_skills']} (Synced: {s['synced']}, Differs: {s['differs']}, Unique: {s['single']})"
    )
    print(
        f"Drift: Cross-Tool={s['cross_tool_drift']} skills, Worktree={s['worktree_drift']} skills | "
        f"Doctor Issues: {doc['total']} (err={doc['by_severity']['error']}, warn={doc['by_severity']['warning']}, info={doc['by_severity']['info']})"
    )
    print()

    # Table header
    hdr_tools = "  ".join(f"{t['short']:>7}" for t in tools)
    print(f"{'Workspace':<42} {'Type':<9} {'Branch':<24} {hdr_tools}   Notes")
    print("-" * (82 + len(tools) * 9))
    for ws in scan["workspaces"]:
        prefix = "  └─ " if ws["type"] == "worktree" else ""
        name = (prefix + ws["label"])[:41]
        branch = (ws["branch"] or "-")[:23]
        counts = []
        for tid in tool_ids:
            slot = ws["tools"][tid]
            if not slot["exists"]:
                counts.append(f"{'-':>7}")
            else:
                lk = f"({slot['symlink_count']}L)" if slot["symlink_count"] else ""
                counts.append(f"{str(slot['skill_count']) + lk:>7}")
        notes = []
        if ws.get("main_drift") and not ws["main_drift"]["in_sync"]:
            md = ws["main_drift"]
            notes.append(f"wt-drift(miss:{md['missing']},diff:{md['differs']},extra:{md['extra']})")
        for tid, dr in ws.get("cross_tool_drift", {}).items():
            if dr["missing"] or dr["differs"]:
                if ws["tools"][tid]["exists"] or ws["id"] == "global" or tid == "claude":
                    notes.append(f"{tid}(- {dr['missing']}/~{dr['differs']})")
        print(f"{name:<42} {ws['type']:<9} {branch:<24} {'  '.join(counts)}   {'; '.join(notes)}")
    return 0


def _cmd_doctor(store: ConfigStore, args: argparse.Namespace) -> int:
    doc = run_doctor(store)
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0
    print(
        f"Doctor Audit: {doc['total']} issues "
        f"(error={doc['by_severity']['error']}, warning={doc['by_severity']['warning']}, info={doc['by_severity']['info']})"
    )
    if not doc["issues"]:
        print("All healthy!")
        return 0
    for iss in doc["issues"]:
        sev = iss["severity"].upper()
        print(f"  [{sev:<7}] [{iss['category']}] {iss['title']}")
        print(f"            {iss['detail']}")
    return 0


def _cmd_global_audit(store: ConfigStore, args: argparse.Namespace) -> int:
    audit = get_global_audit_payload(store)
    if args.json:
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return 0
    s = audit["summary"]
    print(
        f"Global Audit: {s['total_global_skills']} global skills | "
        f"{s['skills_with_local_copies']} with local copies ({s['local_copies_total']} total: "
        f"newer={s['local_newer_count']}, older={s['local_older_count']}, differs={s['local_differs_count']}, same={s['local_same_count']})"
    )
    tool_filter = args.tool
    for sk in audit["skills"]:
        copies = [c for c in sk["local_copies"] if not tool_filter or c["tool"] == tool_filter]
        if not copies and not args.all:
            continue
        g_list = ", ".join(f"{tid}({info['mtime_iso']})" for tid, info in sk["global_tools"].items())
        print(f"\n  {sk['norm']}  [Global: {g_list}]")
        if not copies:
            print("    (clean - no local copies)")
            continue
        for c in copies:
            tag = c["relation"].upper()
            br = f" [{c['branch']}]" if c["branch"] else ""
            lnk = f" -> {c['symlink_target']}" if c["is_symlink"] else ""
            print(f"    - [{tag:<11}] {c['workspace_label']}{br} ({c['tool']})  {c['mtime_iso']}  md5:{c['md5']}{lnk}")
    return 0


def _cmd_serve(store: ConfigStore, args: argparse.Namespace) -> int:
    port = args.port
    server = create_server(store, host=args.host, port=port)
    url = f"http://{args.host}:{port}"
    if args.host in ("0.0.0.0", "::", ""):
        print("WARNING: listening on all interfaces. Anyone on your network can reach the API, and")
        print("         only http://127.0.0.1 / localhost will be accepted as the Host. Prefer --host <your-LAN-IP>.")
        url = f"http://127.0.0.1:{port}"
    print(f"Skill Switchboard running at {url}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Multi-Project, Multi-Worktree, Multi-Agent (.codebuddy/.claude/.cursor/.gemini) Skill Switchboard",
    )
    sub = p.add_subparsers(dest="command")

    # serve
    sp_serve = sub.add_parser("serve", help="Start local Web UI server (default)")
    sp_serve.add_argument("--port", "-p", type=int, default=DEFAULT_PORT)
    sp_serve.add_argument("--host", default="127.0.0.1")
    sp_serve.add_argument("--no-browser", action="store_true")

    # status
    sp_status = sub.add_parser("status", help="Show workspaces, worktrees, tools, and drift summary")
    sp_status.add_argument("--json", action="store_true")

    # doctor
    sp_doc = sub.add_parser("doctor", help="Audit broken symlinks, naming conflicts, cross-tool & worktree drift")
    sp_doc.add_argument("--json", action="store_true")

    # global-audit
    sp_ga = sub.add_parser("global-audit", help="Scan all Global skills and inspect matching local copies in repos/worktrees")
    sp_ga.add_argument("--tool", default=None, help="Filter local copies by tool id (e.g. codebuddy, claude)")
    sp_ga.add_argument("--all", action="store_true", help="Also list clean global skills with no local copies")
    sp_ga.add_argument("--json", action="store_true")

    # sync-tools
    sp_st = sub.add_parser("sync-tools", help="Sync skills across tools (e.g. .codebuddy -> .claude)")
    sp_st.add_argument("--workspace", "-w", default="all", help="Workspace IDs comma-separated or 'all'")
    sp_st.add_argument("--from", dest="source_tool", default="codebuddy", help="Source tool id")
    sp_st.add_argument("--to", dest="target_tools", default="claude", help="Target tool ids comma-separated")
    sp_st.add_argument("--skills", default=None, help="Comma-separated skill names to selectively sync (e.g. api-create,api-doc,code-review)")
    sp_st.add_argument("--mode", choices=["copy", "symlink", "auto"], default="copy")
    sp_st.add_argument("--prune", action="store_true", help="Remove target skills not present in source tool")
    sp_st.add_argument("--apply", action="store_true", help="Execute changes (default is dry-run)")
    sp_st.add_argument("--json", action="store_true")

    # sync-wt
    sp_wt = sub.add_parser("sync-wt", help="Sync skills between a main repo and its worktrees")
    sp_wt.add_argument("repo_group", help="Repo group name (e.g. my-app)")
    sp_wt.add_argument("--source", dest="source_ws", default=None, help="Source workspace id (defaults to main repo)")
    sp_wt.add_argument("--targets", default=None, help="Target workspace ids comma-separated (defaults to all others)")
    sp_wt.add_argument("--tools", default=None, help="Tools comma-separated (defaults to primary tool)")
    sp_wt.add_argument("--skills", default=None, help="Comma-separated skill names to selectively sync")
    sp_wt.add_argument("--mode", choices=["copy", "symlink", "auto"], default="copy")
    sp_wt.add_argument("--merge-newest", action="store_true", help="Per-skill pick newest mtime across all worktrees")
    sp_wt.add_argument("--align-tools", action="store_true", help="Also sync secondary tools inside target worktrees")
    sp_wt.add_argument("--prune", action="store_true")
    sp_wt.add_argument("--apply", action="store_true")
    sp_wt.add_argument("--json", action="store_true")

    # sync-rules
    sp_rules = sub.add_parser("sync-rules", help="Preview or execute all enabled declarative sync rules")
    sp_rules.add_argument("--apply", action="store_true")
    sp_rules.add_argument("--json", action="store_true")

    # fix-naming
    sp_fn = sub.add_parser("fix-naming", help="Normalize underscore names to kebab-case & clean duplicates")
    sp_fn.add_argument("--skill", default=None)
    sp_fn.add_argument("--apply", action="store_true")
    sp_fn.add_argument("--json", action="store_true")

    # clean-broken
    sp_cb = sub.add_parser("clean-broken", help="Remove dangling symlinks")
    sp_cb.add_argument("--apply", action="store_true")
    sp_cb.add_argument("--json", action="store_true")

    # history & rollback
    sp_hist = sub.add_parser("history", help="List automatic backup snapshots")
    sp_hist.add_argument("--json", action="store_true")

    sp_rb = sub.add_parser("rollback", help="Restore files from a backup snapshot ID")
    sp_rb.add_argument("snapshot_id")
    sp_rb.add_argument("--json", action="store_true")

    return p


def main(
    argv: list[str] | None = None,
    base_dir: Path | str | None = None,
    checkout_dir: Path | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Backward compatibility with v1: `python3 skill_manager.py 8787` or no args -> `serve`
    if not argv:
        argv = ["serve"]
    elif len(argv) == 1 and argv[0].isdigit():
        argv = ["serve", "--port", argv[0]]

    parser = build_parser()
    args = parser.parse_args(argv)
    store = open_store(base_dir, checkout_dir)

    cmd = args.command
    if cmd == "serve":
        return _cmd_serve(store, args)
    if cmd == "status":
        return _cmd_status(store, args)
    if cmd == "doctor":
        return _cmd_doctor(store, args)
    if cmd == "global-audit":
        return _cmd_global_audit(store, args)
    if cmd == "sync-tools":
        ws_list = [x.strip() for x in args.workspace.split(",") if x.strip()]
        t_list = [x.strip() for x in args.target_tools.split(",") if x.strip()]
        s_list = [x.strip() for x in args.skills.split(",") if x.strip()] if args.skills else None
        res = sync_cross_tools(
            store,
            workspace_ids=ws_list,
            source_tool=args.source_tool,
            target_tools=t_list,
            mode=args.mode,
            skills=s_list,
            prune_orphans=args.prune,
            dry_run=not args.apply,
        )
        return _print_ops_result(res, args.json)
    if cmd == "sync-wt":
        t_list = [x.strip() for x in args.tools.split(",") if x.strip()] if args.tools else None
        s_list = [x.strip() for x in args.skills.split(",") if x.strip()] if args.skills else None
        if args.merge_newest:
            res = sync_repo_merge_newest(
                store,
                repo_group=args.repo_group,
                tools=t_list,
                skills=s_list,
                mode=args.mode,
                dry_run=not args.apply,
            )
        else:
            dst_list = [x.strip() for x in args.targets.split(",") if x.strip()] if args.targets else None
            res = sync_repo_worktrees(
                store,
                repo_group=args.repo_group,
                source_ws_id=args.source_ws,
                target_ws_ids=dst_list,
                tools=t_list,
                skills=s_list,
                mode=args.mode,
                prune_orphans=args.prune,
                also_align_tools=args.align_tools,
                dry_run=not args.apply,
            )
        return _print_ops_result(res, args.json)
    if cmd == "sync-rules":
        res = run_sync_rules(store, dry_run=not args.apply)
        return _print_ops_result(res, args.json)
    if cmd == "fix-naming":
        res = normalize_skill_naming(store, skill_norm=args.skill, dry_run=not args.apply)
        return _print_ops_result(res, args.json)
    if cmd == "clean-broken":
        res = clean_broken_symlinks(store, dry_run=not args.apply)
        return _print_ops_result(res, args.json)
    if cmd == "history":
        snaps = BackupManager(store).list_snapshots()
        if args.json:
            print(json.dumps(snaps, ensure_ascii=False, indent=2))
            return 0
        if not snaps:
            print("No backup snapshots yet.")
            return 0
        for s in snaps:
            print(f"{s['id']}  {s['created_at']}  ({s['item_count']} items)  {s['label']}")
        return 0
    if cmd == "rollback":
        res = BackupManager(store).rollback(args.snapshot_id)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif "error" in res:
            print(f"ERROR: {res['error']}", file=sys.stderr)
            return 1
        else:
            print(f"Rolled back snapshot {res['snapshot_id']} ({len(res['restored'])} items restored).")
        return 0

    parser.print_help()
    return 0
