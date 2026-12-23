"""Safe, symlink-aware, snapshot-backed Sync Engine for Skill Switchboard."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConfigStore
from .scanner import is_skipped_name, norm_skill_name, scan_all


def _ignore_copy_patterns(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if is_skipped_name(n)}


def _ignore_backup_patterns(_dir: str, names: list[str]) -> set[str]:
    """Like `_ignore_copy_patterns`, but keeps `.git`: the original is about to be removed, history included."""
    return {n for n in names if n != ".git" and is_skipped_name(n)}


def _safe_remove_entry(path: Path) -> None:
    """Safely remove either a symlink, a file, or a directory."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _replace_with_copy(src: Path, dst: Path) -> None:
    """Replace `dst` with a real copy of `src`. `dst` is only removed once the copy is complete."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp-{uuid.uuid4().hex[:6]}"
    try:
        shutil.copytree(src, tmp, symlinks=False, ignore=_ignore_copy_patterns)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    _safe_remove_entry(dst)
    tmp.rename(dst)


def _compute_symlink_target(source_path: Path, target_path: Path, same_workspace: bool) -> str:
    """Use portable relative symlink inside the same workspace; clean abs path across workspaces."""
    src_real = source_path.resolve()
    if same_workspace:
        parent_real = target_path.parent.resolve()
        return os.path.relpath(src_real, parent_real)
    return str(src_real)


def _resolve_effective_mode(requested_mode: str, target_git_mode: str, same_workspace: bool) -> str:
    if requested_mode in ("copy", "symlink"):
        return requested_mode
    # Auto / smart mode:
    # - Never put symlinks into git-tracked folders (would pollute commits)
    # - Prefer symlink for cross-tool in same workspace or global or git-ignored dirs
    if target_git_mode == "tracked":
        return "copy"
    if same_workspace or target_git_mode in ("ignored", "global"):
        return "symlink"
    return "copy"


class BackupManager:
    """Creates restorable snapshots before any destructive sync action."""

    def __init__(self, store: ConfigStore):
        self.store = store
        self.backups_dir = store.backups_dir

    def create_snapshot(self, label: str, paths_to_backup: list[Path]) -> dict[str, Any]:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        snap_id = f"{ts}_{uuid.uuid4().hex[:6]}"
        snap_dir = self.backups_dir / snap_id
        items_dir = snap_dir / "items"
        items_dir.mkdir(parents=True, exist_ok=True)

        entries: list[dict[str, Any]] = []
        seen: set[str] = set()

        for idx, p in enumerate(paths_to_backup):
            p_str = str(p)
            if p_str in seen:
                continue
            seen.add(p_str)

            if p.is_symlink():
                entries.append({
                    "original_path": p_str,
                    "kind": "symlink",
                    "symlink_target": os.readlink(p),
                    "existed": True,
                })
            elif p.is_dir():
                backup_sub = items_dir / f"item_{idx}_{p.name}"
                shutil.copytree(p, backup_sub, symlinks=True, ignore=_ignore_backup_patterns)
                entries.append({
                    "original_path": p_str,
                    "kind": "dir",
                    "backup_rel": backup_sub.relative_to(snap_dir).as_posix(),
                    "existed": True,
                })
            elif p.is_file():
                backup_sub = items_dir / f"item_{idx}_{p.name}"
                shutil.copy2(p, backup_sub)
                entries.append({
                    "original_path": p_str,
                    "kind": "file",
                    "backup_rel": backup_sub.relative_to(snap_dir).as_posix(),
                    "existed": True,
                })
            else:
                entries.append({
                    "original_path": p_str,
                    "kind": "absent",
                    "existed": False,
                })

        manifest = {
            "id": snap_id,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "label": label,
            "item_count": len(entries),
            "entries": entries,
        }
        (snap_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._prune_old_snapshots()
        return manifest

    def _prune_old_snapshots(self) -> None:
        if not self.backups_dir.exists():
            return
        max_keep = max(1, int(self.store.load().get("max_backups", 30)))
        dirs = sorted([d for d in self.backups_dir.iterdir() if d.is_dir()], key=lambda d: d.name, reverse=True)
        # Full bundles (`bundle_*`) and snapshots each have their own quota, so neither pushes the other out.
        bundles = [d for d in dirs if d.name.startswith("bundle_")]
        snaps = [d for d in dirs if not d.name.startswith("bundle_")]
        for old in bundles[max_keep:] + snaps[max_keep:]:
            shutil.rmtree(old, ignore_errors=True)

    def list_snapshots(self) -> list[dict[str, Any]]:
        if not self.backups_dir.exists():
            return []
        result = []
        for d in sorted(self.backups_dir.iterdir(), key=lambda p: p.name, reverse=True):
            mf = d / "manifest.json"
            if not mf.is_file():
                continue
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
                result.append({
                    "id": data["id"],
                    "created_at": data.get("created_at", ""),
                    "label": data.get("label", ""),
                    "item_count": data.get("item_count", 0),
                    "entries": [
                        {
                            "original_path": e["original_path"],
                            "kind": e["kind"],
                            "existed": e.get("existed", False),
                        }
                        for e in data.get("entries", [])
                    ],
                })
            except (json.JSONDecodeError, OSError, KeyError):
                continue
        return result

    def rollback(self, snap_id: str) -> dict[str, Any]:
        # Validate snap_id to prevent path traversal
        if "/" in snap_id or "\\" in snap_id or ".." in snap_id:
            return {"error": "Invalid snapshot ID"}
        snap_dir = self.backups_dir / snap_id
        mf = snap_dir / "manifest.json"
        if not mf.is_file():
            return {"error": f"Snapshot '{snap_id}' not found"}

        manifest = json.loads(mf.read_text(encoding="utf-8"))
        restored = []
        for entry in manifest.get("entries", []):
            orig = Path(entry["original_path"])
            kind = entry["kind"]
            _safe_remove_entry(orig)
            if kind == "absent":
                restored.append({"path": str(orig), "action": "removed_newly_created"})
            elif kind == "symlink":
                orig.parent.mkdir(parents=True, exist_ok=True)
                orig.symlink_to(entry["symlink_target"])
                restored.append({"path": str(orig), "action": "restored_symlink"})
            elif kind == "dir":
                src = snap_dir / entry["backup_rel"]
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, orig, symlinks=True)
                restored.append({"path": str(orig), "action": "restored_dir"})
            elif kind == "file":
                src = snap_dir / entry["backup_rel"]
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, orig)
                restored.append({"path": str(orig), "action": "restored_file"})

        return {"ok": True, "snapshot_id": snap_id, "restored": restored}


def execute_operations(
    store: ConfigStore,
    operations: list[dict[str, Any]],
    dry_run: bool = True,
    snapshot_label: str = "Sync operation",
) -> dict[str, Any]:
    """Execute (or preview) a normalized list of file operations with automatic snapshot backup.

    Supported op types:
      - copy_skill: source_path -> target_path (creates parent dirs, replaces existing dir/symlink)
      - symlink_skill: target_path -> symlink_target (creates parent dirs, replaces existing dir/symlink)
      - delete_skill: removes target_path
      - rename_skill: moves source_path -> target_path (handles case/underscore normalization)
      - skip: no-op informational record
    """
    actionable = [op for op in operations if op["action"] != "skip"]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "actionable_count": len(actionable),
            "skipped_count": len(operations) - len(actionable),
            "snapshot_id": None,
            "results": operations,
        }

    # Collect every path that will be touched for atomic rollback capability
    paths_to_backup: list[Path] = []
    for op in actionable:
        if op.get("target_path"):
            paths_to_backup.append(Path(op["target_path"]))
        if op["action"] == "rename_skill" and op.get("source_path"):
            paths_to_backup.append(Path(op["source_path"]))

    snap_id = None
    if paths_to_backup:
        bm = BackupManager(store)
        snap = bm.create_snapshot(snapshot_label, paths_to_backup)
        snap_id = snap["id"]

    results: list[dict[str, Any]] = []
    for op in operations:
        action = op["action"]
        res = dict(op)
        if action == "skip":
            res["executed"] = False
            res["status"] = "skipped"
            results.append(res)
            continue

        try:
            if action == "copy_skill":
                src = Path(op["source_path"]).resolve()
                dst = Path(op["target_path"])
                if src == dst.resolve() if dst.exists() and not dst.is_symlink() else False:
                    res["executed"] = False
                    res["status"] = "skipped_same_path"
                else:
                    _replace_with_copy(src, dst)
                    res["executed"] = True
                    res["status"] = "copied"

            elif action == "symlink_skill":
                dst = Path(op["target_path"])
                link_target = op["symlink_target"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                _safe_remove_entry(dst)
                dst.symlink_to(link_target)
                res["executed"] = True
                res["status"] = "symlinked"

            elif action == "delete_skill":
                dst = Path(op["target_path"])
                _safe_remove_entry(dst)
                res["executed"] = True
                res["status"] = "deleted"

            elif action == "rename_skill":
                src = Path(op["source_path"])
                dst = Path(op["target_path"])
                if dst.exists() or dst.is_symlink():
                    _safe_remove_entry(dst)
                src.rename(dst)
                res["executed"] = True
                res["status"] = "renamed"

            else:
                res["executed"] = False
                res["status"] = f"unknown_action:{action}"
        except OSError as exc:
            res["executed"] = False
            res["status"] = "error"
            res["error"] = str(exc)

        results.append(res)

    return {
        "ok": all(r.get("status") != "error" for r in results),
        "dry_run": False,
        "actionable_count": len(actionable),
        "skipped_count": len(operations) - len(actionable),
        "snapshot_id": snap_id,
        "results": results,
    }


def _find_skill_in_slot(slot: dict[str, Any], skill_norm: str) -> list[dict[str, Any]]:
    """Return all skill entries in a tool slot matching a normalized skill name."""
    return [s for s in slot["skills"].values() if s["norm"] == skill_norm]


def _plan_single_copy_or_link(
    skill_norm: str,
    src_ws: dict[str, Any],
    src_tool: str,
    src_skill: dict[str, Any],
    dst_ws: dict[str, Any],
    dst_tool: str,
    requested_mode: str,
    normalize_name: bool = True,
) -> list[dict[str, Any]]:
    """Plan syncing one skill from (src_ws, src_tool) to (dst_ws, dst_tool)."""
    ops: list[dict[str, Any]] = []
    if src_ws["id"] == dst_ws["id"] and src_tool == dst_tool:
        return ops

    dst_slot = dst_ws["tools"].get(dst_tool)
    if not dst_slot:
        return ops

    dst_dir = Path(dst_slot["path"])
    same_ws = src_ws["id"] == dst_ws["id"]
    eff_mode = _resolve_effective_mode(requested_mode, dst_slot["git"]["mode"], same_ws)
    target_dir_name = skill_norm if normalize_name else src_skill["name"]
    target_path = dst_dir / target_dir_name
    src_path = Path(src_skill["path"])

    existing_matches = _find_skill_in_slot(dst_slot, skill_norm)
    exact_existing = next((e for e in existing_matches if e["name"] == target_dir_name), None)
    extra_variants = [e for e in existing_matches if e["name"] != target_dir_name]

    warning = None
    if eff_mode == "symlink" and dst_slot["git"]["mode"] == "tracked":
        warning = "Target folder is git-tracked; symlinks may cause issues for teammates."

    # Check if already synced
    if exact_existing and not exact_existing["broken"]:
        same_content = exact_existing["md5"] == src_skill["md5"]
        if eff_mode == "symlink":
            already_linked_to_src = (
                exact_existing["is_symlink"]
                and exact_existing["resolved_path"] == src_skill["resolved_path"]
            )
            if already_linked_to_src and not extra_variants:
                ops.append({
                    "action": "skip",
                    "reason": "already_symlinked",
                    "skill": skill_norm,
                    "source": f"{src_ws['id']}:{src_tool}",
                    "target": f"{dst_ws['id']}:{dst_tool}",
                    "target_path": str(target_path),
                    "mode": eff_mode,
                })
                return ops
        else:
            if same_content and not exact_existing["is_symlink"] and not extra_variants:
                ops.append({
                    "action": "skip",
                    "reason": "already_synced",
                    "skill": skill_norm,
                    "source": f"{src_ws['id']}:{src_tool}",
                    "target": f"{dst_ws['id']}:{dst_tool}",
                    "target_path": str(target_path),
                    "mode": eff_mode,
                })
                return ops

    # Plan main copy or symlink
    if eff_mode == "symlink":
        link_target = _compute_symlink_target(src_path, target_path, same_workspace=same_ws)
        ops.append({
            "action": "symlink_skill",
            "reason": "create_symlink" if not exact_existing else "replace_with_symlink",
            "skill": skill_norm,
            "source": f"{src_ws['id']}:{src_tool}",
            "target": f"{dst_ws['id']}:{dst_tool}",
            "source_path": str(src_path),
            "target_path": str(target_path),
            "symlink_target": link_target,
            "mode": "symlink",
            "warning": warning,
        })
    else:
        ops.append({
            "action": "copy_skill",
            "reason": "create_copy" if not exact_existing else "overwrite_copy",
            "skill": skill_norm,
            "source": f"{src_ws['id']}:{src_tool}",
            "target": f"{dst_ws['id']}:{dst_tool}",
            "source_path": str(src_path),
            "target_path": str(target_path),
            "mode": "copy",
            "warning": warning,
        })

    # Clean up differently-named variants in the same target directory (e.g. stale `api_create` when syncing `api-create`)
    for variant in extra_variants:
        ops.append({
            "action": "delete_skill",
            "reason": f"remove_duplicate_variant({variant['name']})",
            "skill": skill_norm,
            "source": f"{src_ws['id']}:{src_tool}",
            "target": f"{dst_ws['id']}:{dst_tool}",
            "target_path": variant["path"],
            "mode": "cleanup",
        })

    return ops


# ─── High-Level Sync Planners ─────────────────────────────────────────


def sync_single_skill(
    store: ConfigStore,
    skill_norm: str,
    source_ws_id: str,
    source_tool: str,
    targets: list[dict[str, str]],
    mode: str = "copy",
    normalize_name: bool = True,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Sync one skill from (source_ws_id, source_tool) to any list of {workspace, tool} targets."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}

    if source_ws_id not in ws_map:
        return {"error": f"Source workspace '{source_ws_id}' not found"}
    src_ws = ws_map[source_ws_id]
    src_slot = src_ws["tools"].get(source_tool)
    if not src_slot:
        return {"error": f"Tool '{source_tool}' is not enabled"}

    matches = [s for s in _find_skill_in_slot(src_slot, skill_norm) if not s["broken"]]
    if not matches:
        return {"error": f"Skill '{skill_norm}' not found in {source_ws_id}:{source_tool}"}
    src_skill = next((m for m in matches if m["name"] == skill_norm), matches[0])

    ops: list[dict[str, Any]] = []
    for t in targets:
        tws_id = t.get("workspace", "")
        ttool = t.get("tool", "")
        if tws_id not in ws_map:
            ops.append({
                "action": "skip",
                "reason": f"workspace_not_found:{tws_id}",
                "skill": skill_norm,
                "target": f"{tws_id}:{ttool}",
            })
            continue
        ops.extend(
            _plan_single_copy_or_link(
                skill_norm, src_ws, source_tool, src_skill, ws_map[tws_id], ttool, mode, normalize_name
            )
        )

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Sync skill {skill_norm} from {source_ws_id}:{source_tool}",
    )


def sync_cross_tools(
    store: ConfigStore,
    workspace_ids: list[str],
    source_tool: str,
    target_tools: list[str],
    mode: str = "copy",
    skills: list[str] | None = None,
    prune_orphans: bool = False,
    normalize_name: bool = True,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Sync selected (or all) skills from source_tool -> target_tools within each specified workspace."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    skill_filter = {norm_skill_name(s) for s in skills if s} if skills is not None else None

    if "all" in workspace_ids:
        target_ws_list = list(scan["_raw_workspaces"])
    else:
        target_ws_list = [ws_map[wid] for wid in workspace_ids if wid in ws_map]

    if not target_ws_list:
        return {"error": "No matching workspaces found"}

    ops: list[dict[str, Any]] = []
    for ws in target_ws_list:
        src_slot = ws["tools"].get(source_tool)
        if not src_slot or not src_slot["exists"]:
            continue

        # Deduplicate source skills by norm (prefer canonical name)
        src_by_norm: dict[str, dict[str, Any]] = {}
        for sinfo in src_slot["skills"].values():
            if sinfo["broken"]:
                continue
            n = sinfo["norm"]
            if skill_filter is not None and n not in skill_filter:
                continue
            if n not in src_by_norm or sinfo["name"] == n:
                src_by_norm[n] = sinfo

        for ttool in target_tools:
            if ttool == source_tool or ttool not in ws["tools"]:
                continue
            dst_slot = ws["tools"][ttool]

            for norm, src_skill in sorted(src_by_norm.items()):
                ops.extend(
                    _plan_single_copy_or_link(
                        norm, ws, source_tool, src_skill, ws, ttool, mode, normalize_name
                    )
                )

            # Never prune unrelated skills when a selective skill_filter is active
            if prune_orphans and skill_filter is None and dst_slot["exists"]:
                for sinfo in sorted(dst_slot["skills"].values(), key=lambda x: x["name"]):
                    if sinfo["norm"] not in src_by_norm:
                        ops.append({
                            "action": "delete_skill",
                            "reason": "prune_orphan_not_in_source_tool",
                            "skill": sinfo["norm"],
                            "source": f"{ws['id']}:{source_tool}",
                            "target": f"{ws['id']}:{ttool}",
                            "target_path": sinfo["path"],
                            "mode": "prune",
                        })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Cross-tool sync {source_tool} -> {','.join(target_tools)} ({len(target_ws_list)} ws)",
    )


def sync_repo_worktrees(
    store: ConfigStore,
    repo_group: str,
    source_ws_id: str | None = None,
    target_ws_ids: list[str] | None = None,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    mode: str = "copy",
    prune_orphans: bool = False,
    also_align_tools: bool = False,
    align_target_tools: list[str] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Sync selected (or all) skills across a repo group (Main Repo <-> Worktrees)."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    skill_filter = {norm_skill_name(s) for s in skills if s} if skills is not None else None
    rg = next((g for g in scan["repo_groups"] if g["name"] == repo_group), None)
    if not rg:
        return {"error": f"Repo group '{repo_group}' not found"}

    src_id = source_ws_id or rg["main_id"]
    if src_id not in ws_map:
        return {"error": f"Source workspace '{src_id}' not found"}
    src_ws = ws_map[src_id]

    if target_ws_ids:
        dst_ids = [tid for tid in target_ws_ids if tid in ws_map and tid != src_id]
    else:
        dst_ids = [mid for mid in rg["member_ids"] if mid != src_id]

    primary_tool = scan["primary_tool"]
    sync_tools = tools or [primary_tool]

    ops: list[dict[str, Any]] = []
    for tid in sync_tools:
        src_slot = src_ws["tools"].get(tid)
        if not src_slot:
            continue
        src_by_norm: dict[str, dict[str, Any]] = {}
        for sinfo in src_slot["skills"].values():
            if sinfo["broken"]:
                continue
            n = sinfo["norm"]
            if skill_filter is not None and n not in skill_filter:
                continue
            if n not in src_by_norm or sinfo["name"] == n:
                src_by_norm[n] = sinfo

        for dst_id in dst_ids:
            dst_ws = ws_map[dst_id]
            dst_slot = dst_ws["tools"].get(tid)
            if not dst_slot:
                continue

            for norm, src_skill in sorted(src_by_norm.items()):
                ops.extend(
                    _plan_single_copy_or_link(norm, src_ws, tid, src_skill, dst_ws, tid, mode, True)
                )

            if prune_orphans and skill_filter is None and dst_slot["exists"]:
                for sinfo in sorted(dst_slot["skills"].values(), key=lambda x: x["name"]):
                    if sinfo["norm"] not in src_by_norm:
                        ops.append({
                            "action": "delete_skill",
                            "reason": f"prune_orphan_not_in_{src_id}",
                            "skill": sinfo["norm"],
                            "source": f"{src_id}:{tid}",
                            "target": f"{dst_id}:{tid}",
                            "target_path": sinfo["path"],
                            "mode": "prune",
                        })

            # Optionally link secondary tools inside each target worktree to its primary tool
            if also_align_tools and tid == primary_tool:
                secondary_tools = align_target_tools or [
                    t["id"] for t in scan["tools"] if t["id"] != primary_tool
                ]
                for sec_tool in secondary_tools:
                    if sec_tool == primary_tool or sec_tool not in dst_ws["tools"]:
                        continue
                    sec_slot = dst_ws["tools"][sec_tool]
                    eff_sec_mode = _resolve_effective_mode("symlink", sec_slot["git"]["mode"], True)
                    for norm in sorted(src_by_norm.keys()):
                        new_src_path = Path(dst_slot["path"]) / norm
                        target_path = Path(sec_slot["path"]) / norm
                        if eff_sec_mode == "symlink":
                            link_target = _compute_symlink_target(new_src_path, target_path, same_workspace=True)
                            if target_path.is_symlink() and os.readlink(target_path) == link_target:
                                ops.append({
                                    "action": "skip",
                                    "reason": "already_symlinked",
                                    "skill": norm,
                                    "source": f"{dst_id}:{primary_tool}",
                                    "target": f"{dst_id}:{sec_tool}",
                                    "target_path": str(target_path),
                                    "mode": "symlink",
                                })
                            else:
                                ops.append({
                                    "action": "symlink_skill",
                                    "reason": "align_worktree_secondary_tool",
                                    "skill": norm,
                                    "source": f"{dst_id}:{primary_tool}",
                                    "target": f"{dst_id}:{sec_tool}",
                                    "source_path": str(new_src_path),
                                    "target_path": str(target_path),
                                    "symlink_target": link_target,
                                    "mode": "symlink",
                                })
                        else:
                            ops.append({
                                "action": "copy_skill",
                                "reason": "align_worktree_secondary_tool",
                                "skill": norm,
                                "source": f"{src_id}:{primary_tool}",
                                "target": f"{dst_id}:{sec_tool}",
                                "source_path": str(src_by_norm[norm]["path"]),
                                "target_path": str(target_path),
                                "mode": "copy",
                            })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Repo worktree sync {repo_group} ({src_id} -> {len(dst_ids)} targets)",
    )


def sync_repo_merge_newest(
    store: ConfigStore,
    repo_group: str,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    mode: str = "copy",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Per-skill smart merge: for each skill in a repo group, pick the newest mtime copy and sync all members."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    skill_filter = {norm_skill_name(s) for s in skills if s} if skills is not None else None
    rg = next((g for g in scan["repo_groups"] if g["name"] == repo_group), None)
    if not rg:
        return {"error": f"Repo group '{repo_group}' not found"}

    members = [ws_map[mid] for mid in rg["member_ids"] if mid in ws_map]
    sync_tools = tools or [scan["primary_tool"]]
    ops: list[dict[str, Any]] = []

    for tid in sync_tools:
        # Find newest winner per skill norm across all members of the repo group
        winners: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for ws in members:
            slot = ws["tools"].get(tid)
            if not slot:
                continue
            for sinfo in slot["skills"].values():
                if sinfo["broken"]:
                    continue
                n = sinfo["norm"]
                if skill_filter is not None and n not in skill_filter:
                    continue
                prev = winners.get(n)
                if prev is None or sinfo["mtime"] > prev[1]["mtime"]:
                    winners[n] = (ws, sinfo)

        for norm, (src_ws, src_skill) in sorted(winners.items()):
            for dst_ws in members:
                if dst_ws["id"] == src_ws["id"]:
                    continue
                ops.extend(
                    _plan_single_copy_or_link(norm, src_ws, tid, src_skill, dst_ws, tid, mode, True)
                )

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Smart newest merge for repo {repo_group}",
    )


def promote_skill_to_global(
    store: ConfigStore,
    skill_norm: str,
    source_ws_id: str,
    source_tool: str,
    global_tools: list[str],
    secondary_mode: str = "copy",
    remove_project_copies: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Promote a skill from any workspace/tool to Global, optionally linking secondary global tools and pruning project copies."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}

    if source_ws_id not in ws_map:
        return {"error": f"Source workspace '{source_ws_id}' not found"}
    src_ws = ws_map[source_ws_id]
    src_slot = src_ws["tools"].get(source_tool)
    if not src_slot:
        return {"error": f"Tool '{source_tool}' not enabled"}
    matches = [s for s in _find_skill_in_slot(src_slot, skill_norm) if not s["broken"]]
    if not matches:
        return {"error": f"Skill '{skill_norm}' not found in {source_ws_id}:{source_tool}"}
    src_skill = next((m for m in matches if m["name"] == skill_norm), matches[0])

    global_ws = ws_map["global"]
    primary_global_tool = global_tools[0] if global_tools else scan["primary_tool"]
    if primary_global_tool not in global_ws["tools"]:
        return {"error": f"Global tool '{primary_global_tool}' not enabled"}

    ops: list[dict[str, Any]] = []
    primary_global_path = Path(global_ws["tools"][primary_global_tool]["path"]) / skill_norm

    # Step 1: Copy canonical version into primary global tool (unless already there with canonical name)
    if not (source_ws_id == "global" and source_tool == primary_global_tool and src_skill["name"] == skill_norm):
        ops.extend(
            _plan_single_copy_or_link(
                skill_norm, src_ws, source_tool, src_skill, global_ws, primary_global_tool, "copy", True
            )
        )

    # Step 2: Sync/symlink other selected global tools from the primary global copy
    for gtool in global_tools:
        if gtool == primary_global_tool or gtool not in global_ws["tools"]:
            continue
        target_path = Path(global_ws["tools"][gtool]["path"]) / skill_norm
        if secondary_mode == "symlink":
            if target_path.is_symlink() and os.readlink(target_path) == str(primary_global_path):
                ops.append({
                    "action": "skip",
                    "reason": "already_symlinked",
                    "skill": skill_norm,
                    "source": f"global:{primary_global_tool}",
                    "target": f"global:{gtool}",
                    "target_path": str(target_path),
                    "mode": "symlink",
                })
            else:
                ops.append({
                    "action": "symlink_skill",
                    "reason": "link_global_secondary_tool",
                    "skill": skill_norm,
                    "source": f"global:{primary_global_tool}",
                    "target": f"global:{gtool}",
                    "source_path": str(primary_global_path),
                    "target_path": str(target_path),
                    "symlink_target": str(primary_global_path),
                    "mode": "symlink",
                })
        else:
            ops.append({
                "action": "copy_skill",
                "reason": "copy_global_secondary_tool",
                "skill": skill_norm,
                "source": f"{source_ws_id}:{source_tool}",
                "target": f"global:{gtool}",
                "source_path": str(src_skill["path"]),
                "target_path": str(target_path),
                "mode": "copy",
            })

    # Step 3: Optionally delete redundant project/worktree copies
    if remove_project_copies:
        for ws in scan["_raw_workspaces"]:
            if ws["id"] == "global":
                continue
            for tid, slot in ws["tools"].items():
                for sinfo in _find_skill_in_slot(slot, skill_norm):
                    ops.append({
                        "action": "delete_skill",
                        "reason": "cleanup_after_promote_to_global",
                        "skill": skill_norm,
                        "target": f"{ws['id']}:{tid}",
                        "target_path": sinfo["path"],
                        "mode": "cleanup",
                    })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Promote {skill_norm} to Global",
    )


def delete_skill_locations(
    store: ConfigStore,
    skill_norm: str,
    targets: list[dict[str, str]],
    dry_run: bool = True,
) -> dict[str, Any]:
    """Delete a skill from selected (workspace, tool) slots with snapshot backup."""
    items = [{"skill": skill_norm, "workspace": t.get("workspace", ""), "tool": t.get("tool", "")} for t in targets]
    return delete_batch_locations(
        store,
        items=items,
        dry_run=dry_run,
        snapshot_label=f"Delete {skill_norm} from {len(targets)} locations",
    )


def delete_batch_locations(
    store: ConfigStore,
    items: list[dict[str, str]],
    dry_run: bool = True,
    snapshot_label: str | None = None,
) -> dict[str, Any]:
    """Delete multiple {skill, workspace, tool} targets in one atomic backed-up operation."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    ops: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for it in items:
        skill_norm = norm_skill_name(str(it.get("skill", "")))
        ws_id = str(it.get("workspace", ""))
        tid = str(it.get("tool", ""))
        ws = ws_map.get(ws_id)
        if not ws or not skill_norm:
            continue
        slot = ws["tools"].get(tid)
        if not slot:
            continue
        for sinfo in _find_skill_in_slot(slot, skill_norm):
            if sinfo["path"] in seen_paths:
                continue
            seen_paths.add(sinfo["path"])
            ops.append({
                "action": "delete_skill",
                "reason": "user_delete",
                "skill": skill_norm,
                "target": f"{ws_id}:{tid}",
                "target_path": sinfo["path"],
                "mode": "delete",
            })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=snapshot_label or f"Batch delete {len(ops)} skill copy(ies)",
    )


def pull_local_to_global(
    store: ConfigStore,
    skill_norm: str,
    source_ws_id: str,
    source_tool: str,
    target_global_tool: str | None = None,
    remove_source: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Pull edits from a project/worktree copy back into Global, optionally removing the local copy."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    src_ws = ws_map.get(source_ws_id)
    global_ws = ws_map.get("global")
    if not src_ws or source_ws_id == "global":
        return {"error": f"Valid non-global source workspace required (got '{source_ws_id}')"}
    if not global_ws:
        return {"error": "Global workspace not found"}

    src_slot = src_ws["tools"].get(source_tool)
    if not src_slot:
        return {"error": f"Tool '{source_tool}' is not enabled"}
    matches = [s for s in _find_skill_in_slot(src_slot, skill_norm) if not s["broken"]]
    if not matches:
        return {"error": f"Skill '{skill_norm}' not found in {source_ws_id}:{source_tool}"}
    src_skill = next((m for m in matches if m["name"] == skill_norm), matches[0])

    gtool = target_global_tool or scan["primary_tool"]
    if gtool not in global_ws["tools"]:
        return {"error": f"Global tool '{gtool}' is not enabled"}

    ops = _plan_single_copy_or_link(
        skill_norm, src_ws, source_tool, src_skill, global_ws, gtool, "copy", True
    )
    if remove_source:
        ops.append({
            "action": "delete_skill",
            "reason": "remove_local_after_pull_to_global",
            "skill": skill_norm,
            "target": f"{source_ws_id}:{source_tool}",
            "target_path": src_skill["path"],
            "mode": "cleanup",
        })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Pull {skill_norm} from {source_ws_id}:{source_tool} -> global:{gtool}",
    )


def normalize_skill_naming(
    store: ConfigStore,
    skill_norm: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Normalize skill folder names to kebab-case (e.g. api_create -> api-create).

    If BOTH `api-create` and `api_create` exist in the same directory, keeps the
    preferred copy (symlink-backed or canonical or newest) and removes the shadow duplicate.
    """
    scan = scan_all(store, include_content=False)
    ops: list[dict[str, Any]] = []

    for ws in scan["_raw_workspaces"]:
        for tid, slot in ws["tools"].items():
            # Group by norm inside this directory
            by_norm: dict[str, list[dict[str, Any]]] = {}
            for sinfo in slot["skills"].values():
                if skill_norm and sinfo["norm"] != skill_norm:
                    continue
                by_norm.setdefault(sinfo["norm"], []).append(sinfo)

            for norm, group in sorted(by_norm.items()):
                canonical_entry = next((g for g in group if g["name"] == norm), None)
                non_canonical = [g for g in group if g["name"] != norm]
                if not non_canonical:
                    continue

                if canonical_entry:
                    # Canonical name already exists in this dir -> remove non-canonical duplicates
                    for dup in non_canonical:
                        ops.append({
                            "action": "delete_skill",
                            "reason": f"remove_shadow_duplicate({dup['name']} shadowed by {norm})",
                            "skill": norm,
                            "target": f"{ws['id']}:{tid}",
                            "target_path": dup["path"],
                            "mode": "naming_fix",
                        })
                else:
                    # Pick newest non-canonical to rename to canonical, delete any remaining duplicates
                    group_sorted = sorted(non_canonical, key=lambda x: (-x["mtime"], x["name"]))
                    winner = group_sorted[0]
                    target_path = Path(slot["path"]) / norm
                    ops.append({
                        "action": "rename_skill",
                        "reason": f"rename_{winner['name']}_to_{norm}",
                        "skill": norm,
                        "target": f"{ws['id']}:{tid}",
                        "source_path": winner["path"],
                        "target_path": str(target_path),
                        "mode": "naming_fix",
                    })
                    for dup in group_sorted[1:]:
                        ops.append({
                            "action": "delete_skill",
                            "reason": f"remove_duplicate({dup['name']})",
                            "skill": norm,
                            "target": f"{ws['id']}:{tid}",
                            "target_path": dup["path"],
                            "mode": "naming_fix",
                        })

    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Normalize naming ({skill_norm or 'all'})",
    )


def clean_broken_symlinks(store: ConfigStore, dry_run: bool = True) -> dict[str, Any]:
    """Remove all dangling symlinks inside enabled tool skill dirs."""
    scan = scan_all(store, include_content=False)
    ops: list[dict[str, Any]] = []
    for ws in scan["_raw_workspaces"]:
        for tid, slot in ws["tools"].items():
            for sinfo in slot["skills"].values():
                if sinfo["broken"]:
                    ops.append({
                        "action": "delete_skill",
                        "reason": f"remove_broken_symlink(-> {sinfo['symlink_target']})",
                        "skill": sinfo["norm"],
                        "target": f"{ws['id']}:{tid}",
                        "target_path": sinfo["path"],
                        "mode": "cleanup",
                    })
    return execute_operations(store, ops, dry_run=dry_run, snapshot_label="Clean broken symlinks")


def clean_ghost_dirs(
    store: ConfigStore,
    workspace_id: str | None = None,
    tool_id: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Remove leftover directories inside skills/ that lack SKILL.md."""
    scan = scan_all(store, include_content=False)
    ops: list[dict[str, Any]] = []
    for ws in scan["_raw_workspaces"]:
        if workspace_id and ws["id"] != workspace_id:
            continue
        for tid, slot in ws["tools"].items():
            if tool_id and tid != tool_id:
                continue
            for g in slot.get("ghost_dirs", []):
                ops.append({
                    "action": "delete_skill",
                    "reason": "remove_ghost_dir_missing_SKILL.md",
                    "skill": g["name"],
                    "target": f"{ws['id']}:{tid}",
                    "target_path": g["path"],
                    "mode": "cleanup",
                })
    return execute_operations(
        store,
        ops,
        dry_run=dry_run,
        snapshot_label=f"Clean ghost dirs ({workspace_id or 'all'}:{tool_id or 'all'})",
    )


def run_sync_rules(
    store: ConfigStore,
    rule_ids: list[str] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Preview or execute all enabled declarative sync rules."""
    cfg = store.load()
    rules = cfg.get("sync_rules", [])
    selected = [
        r for r in rules
        if r.get("enabled", True) and (not rule_ids or r.get("id") in rule_ids)
    ]
    if not selected:
        return {
            "ok": True,
            "dry_run": dry_run,
            "rules_run": 0,
            "actionable_count": 0,
            "skipped_count": 0,
            "snapshot_id": None,
            "rule_results": [],
        }

    all_ops: list[dict[str, Any]] = []
    rule_summaries: list[dict[str, Any]] = []

    for rule in selected:
        rtype = rule.get("type")
        rname = rule.get("name", rule.get("id", "unnamed"))
        if rtype == "cross_tool":
            plan = sync_cross_tools(
                store,
                workspace_ids=rule.get("workspaces", ["all"]),
                source_tool=rule.get("source_tool", cfg.get("primary_tool", "codebuddy")),
                target_tools=rule.get("target_tools", ["claude"]),
                mode=rule.get("mode", "copy"),
                skills=rule.get("skills") or None,
                prune_orphans=bool(rule.get("prune_orphans", False)),
                dry_run=True,
            )
        elif rtype == "repo_worktrees":
            plan = sync_repo_worktrees(
                store,
                repo_group=rule.get("repo_group", ""),
                source_ws_id=rule.get("source_workspace"),
                target_ws_ids=rule.get("target_workspaces") or None,
                tools=rule.get("tools") or None,
                skills=rule.get("skills") or None,
                mode=rule.get("mode", "copy"),
                prune_orphans=bool(rule.get("prune_orphans", False)),
                also_align_tools=bool(rule.get("also_align_tools", False)),
                align_target_tools=rule.get("align_target_tools") or None,
                dry_run=True,
            )
        else:
            plan = {"error": f"Unknown rule type: {rtype}"}

        if "error" in plan:
            rule_summaries.append({"id": rule.get("id"), "name": rname, "error": plan["error"], "ops": []})
            continue

        tagged_ops = []
        for op in plan.get("results", []):
            op_copy = dict(op)
            op_copy["rule_id"] = rule.get("id")
            op_copy["rule_name"] = rname
            tagged_ops.append(op_copy)
        all_ops.extend(tagged_ops)
        rule_summaries.append({
            "id": rule.get("id"),
            "name": rname,
            "actionable_count": plan.get("actionable_count", 0),
            "skipped_count": plan.get("skipped_count", 0),
        })

    exec_res = execute_operations(
        store,
        all_ops,
        dry_run=dry_run,
        snapshot_label=f"Run {len(selected)} sync rule(s)",
    )
    exec_res["rules_run"] = len(selected)
    exec_res["rule_summaries"] = rule_summaries
    return exec_res
