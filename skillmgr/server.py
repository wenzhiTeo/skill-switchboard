"""Local HTTP server + REST API for Skill Switchboard.

Security model: the server only listens on loopback by default and only answers requests whose
Host/Origin point at itself; POST bodies must be JSON. This stops other web pages open in the same
browser (CSRF) and DNS-rebinding sites from driving the file-system operations behind the API.
"""

from __future__ import annotations

import json
import mimetypes
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import ConfigStore, DEFAULT_PORT
from .doctor import run_doctor
from .hub import (
    build_switchboard,
    consolidate_to_hub,
    delete_scope_skill,
    graduate_skill,
    graduate_skills_batch,
    sync_shared_to_all_worktrees,
    toggle_agent_skill,
)
from .restore import (
    create_full_backup_bundle,
    list_backup_bundles,
    materialize_target,
    restore_from_bundle,
)
from .scanner import (
    get_global_audit_payload,
    get_skill_diff_payload,
    get_skill_view_payload,
    get_workspace_inspect_payload,
    scan_all,
)
from .sync import (
    BackupManager,
    clean_broken_symlinks,
    clean_ghost_dirs,
    delete_batch_locations,
    delete_skill_locations,
    normalize_skill_naming,
    promote_skill_to_global,
    pull_local_to_global,
    run_sync_rules,
    sync_cross_tools,
    sync_repo_merge_newest,
    sync_repo_worktrees,
    sync_single_skill,
)

WEB_DIR = Path(__file__).resolve().parent / "web"


def restore_command() -> str:
    """Shell command for the restore CLI that works from a checkout as well as from any installed copy."""
    script = Path(__file__).resolve().parent.parent / "skill_restore.py"
    if script.is_file():
        return f'python3 "{script}"'
    return f'"{sys.executable}" -m skillmgr.restore_cli'


MAX_BODY_BYTES = 2 * 1024 * 1024
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_WILDCARD_HOSTS = ("", "0.0.0.0", "::")

# Payload keys whose values end up as a single path segment (skill dir, repo scope dir).
_NAME_KEYS = ("skill", "scope", "target_scope", "repo", "repo_group")
_NAME_LIST_KEYS = ("skills",)
_ITEM_LIST_KEYS = ("items",)


def is_safe_path_segment(value: Any) -> bool:
    """True if `value` can be joined onto a directory without escaping it."""
    if not isinstance(value, str):
        return False
    if value in (".", "..") or "\x00" in value:
        return False
    return "/" not in value and "\\" not in value


def find_unsafe_name(payload: dict[str, Any]) -> str | None:
    """Return a description of the first name in `payload` that could traverse paths, else None."""
    for key in _NAME_KEYS:
        if key in payload and payload[key] not in (None, "") and not is_safe_path_segment(str(payload[key])):
            return f"{key}={payload[key]!r}"
    for key in _NAME_LIST_KEYS:
        vals = payload.get(key)
        if isinstance(vals, list):
            for v in vals:
                if not is_safe_path_segment(str(v)):
                    return f"{key}[]={v!r}"
    for key in _ITEM_LIST_KEYS:
        items = payload.get(key)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    bad = find_unsafe_name(it)
                    if bad:
                        return f"{key}[].{bad}"
    return None


def allowed_hosts(bind_host: str, port: int) -> set[str]:
    """Host header values accepted by the server (blocks DNS-rebinding)."""
    names = set(_LOOPBACK_HOSTS)
    if bind_host not in _WILDCARD_HOSTS:
        names.add(f"[{bind_host}]" if ":" in bind_host and not bind_host.startswith("[") else bind_host)
    return {f"{n}:{port}" for n in names}


def _strip_internal(scan_data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in scan_data.items() if not k.startswith("_")}


class SkillManagerAPI:
    """Pure-Python request dispatcher (easily testable without sockets too)."""

    def __init__(self, store: ConfigStore):
        self.store = store

    def get_scan(self) -> dict[str, Any]:
        data = scan_all(self.store, include_content=False)
        doctor = run_doctor(self.store, scan_data=data)
        global_audit = get_global_audit_payload(self.store, scan_data=data)
        out = _strip_internal(data)
        out["doctor"] = doctor
        out["global_audit"] = global_audit
        out["config"] = self.store.load()
        return out

    def get_global_audit(self) -> dict[str, Any]:
        return get_global_audit_payload(self.store)

    def get_diff(self, skill_norm: str) -> dict[str, Any]:
        if not skill_norm:
            return {"error": "skill parameter required"}
        return get_skill_diff_payload(self.store, skill_norm)

    def get_view(self, skill_norm: str, workspace_id: str | None = None, tool_id: str | None = None) -> dict[str, Any]:
        if not skill_norm:
            return {"error": "skill parameter required"}
        return get_skill_view_payload(self.store, skill_norm, workspace_id=workspace_id, tool_id=tool_id)

    def get_workspace(self, workspace_id: str, tool_id: str | None = None) -> dict[str, Any]:
        if not workspace_id:
            return {"error": "id parameter required"}
        return get_workspace_inspect_payload(self.store, workspace_id, tool_id=tool_id)

    def get_doctor(self) -> dict[str, Any]:
        return run_doctor(self.store)

    def get_backups(self) -> dict[str, Any]:
        bm = BackupManager(self.store)
        return {
            "snapshots": bm.list_snapshots(),
            "bundles": list_backup_bundles(self.store),
            "restore_cli": restore_command(),
        }

    def get_switchboard(self) -> dict[str, Any]:
        sb = build_switchboard(self.store)
        sb["restore_cli"] = restore_command()
        return sb

    def post_hub_toggle(self, payload: dict[str, Any]) -> dict[str, Any]:
        return toggle_agent_skill(
            self.store,
            scope=str(payload.get("scope", "global")),
            skill_norm=str(payload.get("skill", "")),
            tool_id=str(payload.get("tool", "")),
            enable=bool(payload.get("enable", True)),
            source_path=str(payload["source_path"]) if payload.get("source_path") else None,
        )

    def post_hub_consolidate(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_choices = payload.get("choices")
        choices = (
            {str(k): str(v) for k, v in raw_choices.items() if v}
            if isinstance(raw_choices, dict) else None
        )
        return consolidate_to_hub(
            self.store,
            scope=str(payload.get("scope", "all")),
            dry_run=bool(payload.get("dry_run", True)),
            choices=choices,
        )

    def post_hub_graduate(self, payload: dict[str, Any]) -> dict[str, Any]:
        return graduate_skill(
            self.store,
            skill_norm=str(payload.get("skill", "")),
            source_ws=str(payload.get("source_ws", "")),
            target_scope=str(payload.get("target_scope", "global")),
            enable_tools=payload.get("enable_tools") or None,
            clean_local=bool(payload.get("clean_local", True)),
        )

    def post_hub_graduate_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        return graduate_skills_batch(
            self.store,
            items=payload.get("items") or [],
            target_scope=str(payload.get("target_scope", "global")),
            clean_local=bool(payload.get("clean_local", True)),
        )

    def post_hub_sync_worktrees(self, payload: dict[str, Any]) -> dict[str, Any]:
        return sync_shared_to_all_worktrees(self.store, repo_scope=str(payload.get("repo", "")))

    def post_hub_delete_skill(self, payload: dict[str, Any]) -> dict[str, Any]:
        return delete_scope_skill(
            self.store,
            scope=str(payload.get("scope", "global")),
            skill_norm=str(payload.get("skill", "")),
        )

    def post_inbox_dismiss(self, payload: dict[str, Any]) -> dict[str, Any]:
        iid = str(payload.get("id", "")).strip()
        cfg = self.store.load()
        dismissed = cfg.setdefault("dismissed_inbox_ids", [])
        if iid and iid not in dismissed:
            dismissed.append(iid)
            self.store.save(cfg)
        return {"ok": True}

    def post_materialize(self, payload: dict[str, Any]) -> dict[str, Any]:
        return materialize_target(
            self.store,
            target=str(payload.get("target", "all")),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_backup_bundle(self, payload: dict[str, Any]) -> dict[str, Any]:
        return create_full_backup_bundle(
            self.store,
            label=str(payload.get("label") or "manual-backup"),
        )

    def post_restore_bundle(self, payload: dict[str, Any]) -> dict[str, Any]:
        return restore_from_bundle(
            self.store,
            bundle_id=str(payload.get("bundle_id", "")),
            target=str(payload.get("target", "all")),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_rollback(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap_id = str(payload.get("snapshot_id", "")).strip()
        if not snap_id:
            return {"error": "snapshot_id required"}
        bm = BackupManager(self.store)
        return bm.rollback(snap_id)

    def post_sync_skill(self, payload: dict[str, Any]) -> dict[str, Any]:
        return sync_single_skill(
            self.store,
            skill_norm=str(payload.get("skill", "")),
            source_ws_id=str(payload.get("source_workspace", "")),
            source_tool=str(payload.get("source_tool", "")),
            targets=payload.get("targets", []),
            mode=str(payload.get("mode", "copy")),
            normalize_name=bool(payload.get("normalize_name", True)),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_sync_tools(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_skills = payload.get("skills")
        skills = raw_skills if isinstance(raw_skills, list) else None
        return sync_cross_tools(
            self.store,
            workspace_ids=payload.get("workspaces", []),
            source_tool=str(payload.get("source_tool", "")),
            target_tools=payload.get("target_tools", []),
            mode=str(payload.get("mode", "copy")),
            skills=skills,
            prune_orphans=bool(payload.get("prune_orphans", False)),
            normalize_name=bool(payload.get("normalize_name", True)),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_sync_worktrees(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_skills = payload.get("skills")
        skills = raw_skills if isinstance(raw_skills, list) else None
        if payload.get("strategy") == "merge_newest":
            return sync_repo_merge_newest(
                self.store,
                repo_group=str(payload.get("repo_group", "")),
                tools=payload.get("tools") or None,
                skills=skills,
                mode=str(payload.get("mode", "copy")),
                dry_run=bool(payload.get("dry_run", True)),
            )
        return sync_repo_worktrees(
            self.store,
            repo_group=str(payload.get("repo_group", "")),
            source_ws_id=payload.get("source_workspace") or None,
            target_ws_ids=payload.get("target_workspaces") or None,
            tools=payload.get("tools") or None,
            skills=skills,
            mode=str(payload.get("mode", "copy")),
            prune_orphans=bool(payload.get("prune_orphans", False)),
            also_align_tools=bool(payload.get("also_align_tools", False)),
            align_target_tools=payload.get("align_target_tools") or None,
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_promote_global(self, payload: dict[str, Any]) -> dict[str, Any]:
        return promote_skill_to_global(
            self.store,
            skill_norm=str(payload.get("skill", "")),
            source_ws_id=str(payload.get("source_workspace", "")),
            source_tool=str(payload.get("source_tool", "")),
            global_tools=payload.get("global_tools", []),
            secondary_mode=str(payload.get("secondary_mode", "copy")),
            remove_project_copies=bool(payload.get("remove_project_copies", False)),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_delete_skill(self, payload: dict[str, Any]) -> dict[str, Any]:
        return delete_skill_locations(
            self.store,
            skill_norm=str(payload.get("skill", "")),
            targets=payload.get("targets", []),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_delete_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        return delete_batch_locations(
            self.store,
            items=payload.get("items", []),
            dry_run=bool(payload.get("dry_run", True)),
            snapshot_label=payload.get("label") or None,
        )

    def post_pull_global(self, payload: dict[str, Any]) -> dict[str, Any]:
        return pull_local_to_global(
            self.store,
            skill_norm=str(payload.get("skill", "")),
            source_ws_id=str(payload.get("source_workspace", "")),
            source_tool=str(payload.get("source_tool", "")),
            target_global_tool=payload.get("target_global_tool") or None,
            remove_source=bool(payload.get("remove_source", False)),
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_fix_naming(self, payload: dict[str, Any]) -> dict[str, Any]:
        return normalize_skill_naming(
            self.store,
            skill_norm=payload.get("skill") or None,
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_clean_broken(self, payload: dict[str, Any]) -> dict[str, Any]:
        return clean_broken_symlinks(self.store, dry_run=bool(payload.get("dry_run", True)))

    def post_clean_ghosts(self, payload: dict[str, Any]) -> dict[str, Any]:
        return clean_ghost_dirs(
            self.store,
            workspace_id=payload.get("workspace") or None,
            tool_id=payload.get("tool") or None,
            dry_run=bool(payload.get("dry_run", True)),
        )

    def post_category(self, payload: dict[str, Any]) -> dict[str, Any]:
        skill = str(payload.get("skill", "")).strip()
        cat = str(payload.get("category", "auto")).strip()
        if not skill:
            return {"error": "skill required"}
        cfg = self.store.load()
        if cat in ("", "auto"):
            cfg["categories"].pop(skill, None)
        else:
            cfg["categories"][skill] = cat
        self.store.save(cfg)
        return {"ok": True, "skill": skill, "category": cfg["categories"].get(skill, "auto")}

    def post_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Update settings: primary_tool, tools toggle/add, scan_roots, custom_projects, hidden_workspaces."""
        cfg = self.store.load()
        action = str(payload.get("action", "")).strip()

        if action == "set_primary_tool":
            tid = str(payload.get("tool_id", "")).strip()
            if tid not in cfg["tools"]:
                return {"error": f"Unknown tool '{tid}'"}
            cfg["primary_tool"] = tid
            cfg["tools"][tid]["enabled"] = True

        elif action == "toggle_tool":
            tid = str(payload.get("tool_id", "")).strip()
            if tid not in cfg["tools"]:
                return {"error": f"Unknown tool '{tid}'"}
            enabled = bool(payload.get("enabled", True))
            cfg["tools"][tid]["enabled"] = enabled
            if not enabled and cfg["primary_tool"] == tid:
                other = next((k for k, v in cfg["tools"].items() if v.get("enabled")), None)
                if other:
                    cfg["primary_tool"] = other

        elif action == "add_tool":
            tid = str(payload.get("id", "")).strip().lower()
            if not tid:
                return {"error": "Tool id required"}
            cfg["tools"][tid] = {
                "id": tid,
                "label": str(payload.get("label") or tid),
                "short": str(payload.get("short") or tid[:2]).upper()[:3],
                "color": str(payload.get("color") or "#475569"),
                "bg": str(payload.get("bg") or "#f1f5f9"),
                "global_dir": str(payload.get("global_dir") or f"~/.{tid}/skills"),
                "project_dir": str(payload.get("project_dir") or f".{tid}/skills"),
                "enabled": True,
            }

        elif action == "add_scan_root":
            rpath = str(payload.get("path", "")).strip()
            if not rpath:
                return {"error": "path required"}
            expanded = str(Path(rpath).expanduser())
            if not Path(expanded).is_dir():
                return {"error": f"Directory not found: {expanded}"}
            if expanded not in cfg["scan_roots"]:
                cfg["scan_roots"].append(expanded)

        elif action == "remove_scan_root":
            rpath = str(payload.get("path", "")).strip()
            cfg["scan_roots"] = [r for r in cfg["scan_roots"] if r != rpath]

        elif action == "add_project":
            name = str(payload.get("name", "")).strip()
            ppath = str(payload.get("path", "")).strip()
            label = str(payload.get("label", "")).strip() or name
            if not name or not ppath:
                return {"error": "name and path required"}
            expanded = Path(ppath).expanduser()
            if not expanded.is_dir():
                return {"error": f"Directory not found: {expanded}"}
            cfg["custom_projects"][name] = {"path": str(expanded), "label": label}

        elif action == "remove_project":
            name = str(payload.get("name", "")).strip()
            cfg["custom_projects"].pop(name, None)

        elif action == "hide_workspace":
            ws_id = str(payload.get("workspace_id", "")).strip()
            if ws_id and ws_id != "global" and ws_id not in cfg["hidden_workspaces"]:
                cfg["hidden_workspaces"].append(ws_id)

        elif action == "show_workspace":
            ws_id = str(payload.get("workspace_id", "")).strip()
            cfg["hidden_workspaces"] = [x for x in cfg["hidden_workspaces"] if x != ws_id]

        elif action == "set_defaults":
            if payload.get("default_cross_tool_mode") in ("symlink", "copy", "auto"):
                cfg["default_cross_tool_mode"] = payload["default_cross_tool_mode"]
            if payload.get("default_worktree_mode") in ("symlink", "copy", "auto"):
                cfg["default_worktree_mode"] = payload["default_worktree_mode"]

        else:
            return {"error": f"Unknown config action: {action}"}

        self.store.save(cfg)
        return {"ok": True, "config": cfg}

    def post_rules(self, payload: dict[str, Any]) -> dict[str, Any]:
        """CRUD + execution for declarative sync rules."""
        action = str(payload.get("action", "")).strip()
        cfg = self.store.load()
        rules: list[dict[str, Any]] = cfg.setdefault("sync_rules", [])

        if action == "save":
            rule = payload.get("rule", {})
            if not isinstance(rule, dict) or not rule.get("type"):
                return {"error": "Valid rule with 'type' required"}
            rid = rule.get("id") or f"rule_{uuid.uuid4().hex[:8]}"
            rule["id"] = rid
            rule.setdefault("enabled", True)
            idx = next((i for i, r in enumerate(rules) if r.get("id") == rid), None)
            if idx is not None:
                rules[idx] = rule
            else:
                rules.append(rule)
            self.store.save(cfg)
            return {"ok": True, "rule": rule, "sync_rules": rules}

        if action == "delete":
            rid = str(payload.get("id", "")).strip()
            cfg["sync_rules"] = [r for r in rules if r.get("id") != rid]
            self.store.save(cfg)
            return {"ok": True, "sync_rules": cfg["sync_rules"]}

        if action == "toggle":
            rid = str(payload.get("id", "")).strip()
            for r in rules:
                if r.get("id") == rid:
                    r["enabled"] = bool(payload.get("enabled", True))
            self.store.save(cfg)
            return {"ok": True, "sync_rules": rules}

        if action == "run":
            return run_sync_rules(
                self.store,
                rule_ids=payload.get("rule_ids") or None,
                dry_run=bool(payload.get("dry_run", True)),
            )

        return {"error": f"Unknown rules action: {action}"}


def make_handler(api: SkillManagerAPI):
    # Every POST scans, snapshots and then moves files; two running at once (a double click, two tabs)
    # would each act on a scan the other is invalidating. One at a time.
    mutation_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _reject_cross_site(self) -> bool:
            """Send 403 and return True unless the request comes from this server's own page."""
            port = self.server.server_address[1]
            hosts = allowed_hosts(str(self.server.server_address[0]), port)
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in hosts:
                self._send_json({"error": "forbidden: unexpected Host header"}, 403)
                return True
            origin = (self.headers.get("Origin") or "").strip()
            if origin and urlparse(origin).netloc.lower() not in hosts:
                self._send_json({"error": "forbidden: cross-origin request"}, 403)
                return True
            if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
                self._send_json({"error": "forbidden: cross-site request"}, 403)
                return True
            return False

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > MAX_BODY_BYTES:
                return {}
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(body)
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def _send_json(self, data: dict[str, Any], code: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, rel_path: str) -> None:
            safe = (WEB_DIR / rel_path).resolve()
            if not str(safe).startswith(str(WEB_DIR.resolve())) or not safe.is_file():
                self._send_json({"error": "not found"}, 404)
                return
            content = safe.read_bytes()
            ctype, _ = mimetypes.guess_type(str(safe))
            ctype = ctype or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:
            if self._reject_cross_site():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._send_static("index.html")
            elif path in ("/app.css", "/app.js", "/i18n.js"):
                self._send_static(path.lstrip("/"))
            elif path == "/api/scan":
                self._send_json(api.get_scan())
            elif path == "/api/switchboard":
                self._send_json(api.get_switchboard())
            elif path == "/api/diff":
                qs = parse_qs(parsed.query)
                skill = qs.get("skill", [""])[0]
                if skill and not is_safe_path_segment(skill):
                    self._send_json({"error": "invalid skill name"}, 400)
                    return
                self._send_json(api.get_diff(skill))
            elif path == "/api/view":
                qs = parse_qs(parsed.query)
                if qs.get("skill") and not is_safe_path_segment(qs["skill"][0]):
                    self._send_json({"error": "invalid skill name"}, 400)
                    return
                self._send_json(
                    api.get_view(
                        qs.get("skill", [""])[0],
                        workspace_id=qs.get("workspace", [None])[0],
                        tool_id=qs.get("tool", [None])[0],
                    )
                )
            elif path == "/api/workspace":
                qs = parse_qs(parsed.query)
                self._send_json(
                    api.get_workspace(
                        qs.get("id", [""])[0],
                        tool_id=qs.get("tool", [None])[0],
                    )
                )
            elif path == "/api/doctor":
                self._send_json(api.get_doctor())
            elif path == "/api/global-audit":
                self._send_json(api.get_global_audit())
            elif path == "/api/backups":
                self._send_json(api.get_backups())
            else:
                self._send_json({"error": "not found"}, 404)

        def do_POST(self) -> None:
            if self._reject_cross_site():
                return
            # JSON-only: a cross-origin page cannot send this without a CORS preflight, which we never grant.
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, 415)
                return
            if int(self.headers.get("Content-Length", 0) or 0) > MAX_BODY_BYTES:
                self._send_json({"error": "request body too large"}, 413)
                return
            parsed = urlparse(self.path)
            path = parsed.path
            payload = self._read_json()
            bad = find_unsafe_name(payload)
            if bad:
                self._send_json({"error": f"invalid name (path separators or '..' not allowed): {bad}"}, 400)
                return

            routes = {
                "/api/hub/toggle": api.post_hub_toggle,
                "/api/hub/consolidate": api.post_hub_consolidate,
                "/api/hub/graduate": api.post_hub_graduate,
                "/api/hub/graduate-batch": api.post_hub_graduate_batch,
                "/api/hub/sync-worktrees": api.post_hub_sync_worktrees,
                "/api/hub/delete-skill": api.post_hub_delete_skill,
                "/api/inbox/dismiss": api.post_inbox_dismiss,
                "/api/restore/materialize": api.post_materialize,
                "/api/restore/bundle": api.post_backup_bundle,
                "/api/restore/apply-bundle": api.post_restore_bundle,
                "/api/sync/skill": api.post_sync_skill,
                "/api/sync/tools": api.post_sync_tools,
                "/api/sync/worktrees": api.post_sync_worktrees,
                "/api/sync/promote-global": api.post_promote_global,
                "/api/sync/pull-global": api.post_pull_global,
                "/api/sync/delete": api.post_delete_skill,
                "/api/sync/delete-batch": api.post_delete_batch,
                "/api/sync/fix-naming": api.post_fix_naming,
                "/api/sync/clean-broken": api.post_clean_broken,
                "/api/sync/clean-ghosts": api.post_clean_ghosts,
                "/api/categories": api.post_category,
                "/api/config": api.post_config,
                "/api/rules": api.post_rules,
                "/api/backups/rollback": api.post_rollback,
            }
            fn = routes.get(path)
            if fn is None:
                self._send_json({"error": "not found"}, 404)
                return
            with mutation_lock:
                res = fn(payload)
            code = 400 if "error" in res and not res.get("ok") else 200
            self._send_json(res, code)

    return Handler


def create_server(store: ConfigStore, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    api = SkillManagerAPI(store)
    return ThreadingHTTPServer((host, port), make_handler(api))
