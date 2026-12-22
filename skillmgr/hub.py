"""Central Hub + 3-Agent Switchboard + Action Inbox Engine (v3).

Architecture:
  - Global Hub: `~/.skills/<skill-norm>/`
  - Repo Hub:   `~/.skills/repos/<repo-group>/<skill-norm>/`
    (Stored under `~/.skills/repos/` so team Git repos stay 100% clean in `git status`,
     while all worktrees of that repo share the exact same canonical skills!)
  - Worktree Experimental Skills:
    Normal physical directories inside `<worktree>/.<tool>/skills/<name>/` (not symlinked
    to Hub) stay completely isolated to that worktree until graduated!
  - Antigravity (`gemini`) Global activation:
    Managed cleanly via `~/.gemini/config/skills.json` (`entries` with absolute path +
    `include_only`), avoiding file duplication and preserving script/credential paths.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import ConfigStore
from .scanner import (
    norm_skill_name,
    read_skill_entry,
    scan_all,
)
from .sync import BackupManager, _replace_with_copy, _safe_remove_entry


def _scan_hub_dir(hub_dir: Path) -> dict[str, dict[str, Any]]:
    """Scan all canonical skills inside a hub directory (`~/.skills` or `~/.skills/repos/<repo>`)."""
    out: dict[str, dict[str, Any]] = {}
    if not hub_dir.is_dir():
        return out
    for child in sorted(hub_dir.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith(".") or child.name == "repos" or not child.is_dir():
            continue
        info = read_skill_entry(child, include_content=False)
        if info and not info["broken"]:
            out[info["norm"]] = info
    return out


def _read_skills_json(manifest_path: Path) -> dict[str, Any]:
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _write_skills_json(manifest_path: Path, data: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)


def _update_manifest_for_skill(
    manifest_path: Path,
    hub_dir: Path,
    skill_norm: str,
    enable: bool,
    all_available_in_dir: list[str] | None = None,
) -> None:
    """Enable or disable `skill_norm` from `hub_dir` inside an Antigravity `skills.json` manifest.

    Uses absolute path for `hub_dir` (since `~/` shorthand does not expand in all AGY loaders).
    Also handles removing `skill_norm` from other mounted source entries when disabling!
    """
    data = _read_skills_json(manifest_path)
    entries: list[dict[str, Any]] = list(data.get("entries") or [])
    hub_abs = str(hub_dir.resolve())

    if enable:
        # Find or create entry for hub_abs
        entry = next(
            (e for e in entries if isinstance(e, dict) and str(Path(e.get("path", "")).expanduser().resolve()) == hub_abs),
            None,
        )
        if entry is None:
            entries.append({"path": hub_abs, "include_only": [skill_norm]})
        else:
            entry["path"] = hub_abs
            inc = entry.get("include_only")
            if isinstance(inc, list):
                if skill_norm not in inc:
                    inc.append(skill_norm)
                    inc.sort()
            # If include_only was omitted, all skills in hub_abs are already included; check exclude
            exc = entry.get("exclude")
            if isinstance(exc, list) and skill_norm in exc:
                exc.remove(skill_norm)
    else:
        new_entries: list[dict[str, Any]] = []
        for e in entries:
            if not isinstance(e, dict) or not e.get("path"):
                new_entries.append(e)
                continue
            epath = Path(str(e["path"])).expanduser()
            inc = e.get("include_only")
            if isinstance(inc, list):
                filtered = [x for x in inc if norm_skill_name(x) != skill_norm]
                if filtered:
                    e_copy = dict(e)
                    e_copy["include_only"] = filtered
                    new_entries.append(e_copy)
                # If include_only becomes empty, drop this entry cleanly!
            else:
                # Entry had no include_only (mounted whole folder like ~/.claude/skills)
                if epath.is_dir():
                    siblings = [
                        d.name for d in sorted(epath.iterdir())
                        if d.is_dir() and not d.name.startswith(".") and ((d / "SKILL.md").is_file() or (d / "skill.md").is_file())
                    ]
                    if any(norm_skill_name(s) == skill_norm for s in siblings):
                        remaining = [s for s in siblings if norm_skill_name(s) != skill_norm]
                        if remaining:
                            e_copy = dict(e)
                            e_copy["include_only"] = remaining
                            new_entries.append(e_copy)
                        continue
                new_entries.append(e)
        entries = new_entries

    if entries or data.get("inherits"):
        data["entries"] = entries
        _write_skills_json(manifest_path, data)
    elif manifest_path.is_file():
        manifest_path.unlink()


# ─── Switchboard Read Model (Scopes + 3-Agent Toggle States + Inbox) ──


def build_switchboard(store: ConfigStore) -> dict[str, Any]:
    """Build the complete, zero-learning-curve Switchboard payload for Web UI & CLI."""
    cfg = store.load()
    hub_root = store.hub_dir(cfg)
    global_hub_dir = hub_root / "global"
    scan = scan_all(store, include_content=False)
    tools = scan["tools"]
    tool_ids = [t["id"] for t in tools]
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    dismissed = set(cfg.get("dismissed_inbox_ids", []))

    global_hub_skills = _scan_hub_dir(global_hub_dir)

    # ── 1. Global Scope Switchboard ───────────────────────────────────
    global_ws = ws_map["global"]
    global_norms: set[str] = set(global_hub_skills.keys())
    for tid in tool_ids:
        for sinfo in global_ws["tools"][tid]["skills"].values():
            if not sinfo["broken"]:
                global_norms.add(sinfo["norm"])

    global_rows: list[dict[str, Any]] = []
    unconsolidated_global_count = 0

    for norm in sorted(global_norms):
        hub_info = global_hub_skills.get(norm)
        # Collect copies across the enabled tools in Global
        agent_cells: dict[str, dict[str, Any]] = {}
        candidates: list[dict[str, Any]] = []
        if hub_info:
            candidates.append({**hub_info, "_origin": "hub"})

        for tid in tool_ids:
            slot = global_ws["tools"][tid]
            matches = [s for s in slot["skills"].values() if s["norm"] == norm and not s["broken"]]
            sinfo = next((m for m in matches if m["name"] == norm), matches[0] if matches else None)
            if sinfo:
                candidates.append({**sinfo, "_origin": tid})

        if not candidates:
            continue

        newest = max(candidates, key=lambda c: c["mtime"])
        canonical_md5 = hub_info["md5"] if hub_info else newest["md5"]
        in_hub = hub_info is not None
        if not in_hub:
            unconsolidated_global_count += 1

        for tid in tool_ids:
            slot = global_ws["tools"][tid]
            matches = [s for s in slot["skills"].values() if s["norm"] == norm]
            sinfo = next((m for m in matches if m["name"] == norm), matches[0] if matches else None)
            if not sinfo:
                agent_cells[tid] = {"state": "off"}
            elif sinfo["broken"]:
                agent_cells[tid] = {"state": "broken", "path": sinfo["path"]}
            else:
                linked_to_hub = bool(
                    hub_info and (
                        (sinfo["is_symlink"] and sinfo["resolved_path"] == hub_info["resolved_path"])
                        or (sinfo.get("via_manifest") and sinfo["resolved_path"] == hub_info["resolved_path"])
                    )
                )
                outdated = sinfo["md5"] != canonical_md5
                agent_cells[tid] = {
                    "state": "outdated" if outdated else "on",
                    "via": "manifest" if sinfo.get("via_manifest") else ("hub_link" if linked_to_hub else ("symlink" if sinfo["is_symlink"] else "local")),
                    "linked_to_hub": linked_to_hub,
                    "md5": sinfo["md5"],
                    "mtime": sinfo["mtime"],
                    "mtime_iso": sinfo["mtime_iso"],
                    "path": sinfo["path"],
                    "raw_name": sinfo["name"],
                }

        global_rows.append({
            "norm": norm,
            "description": (hub_info or newest)["description"],
            "in_hub": in_hub,
            "hub_path": hub_info["path"] if hub_info else None,
            "hub_md5": hub_info["md5"] if hub_info else None,
            "latest_md5": newest["md5"],
            "latest_mtime": newest["mtime"],
            "latest_mtime_iso": newest["mtime_iso"],
            "latest_origin": newest["_origin"],
            "files_count": (hub_info or newest)["files_count"],
            "lines": (hub_info or newest)["lines"],
            "agents": agent_cells,
        })

    # ── 2. Project / Repo Scopes (Repo Shared + Worktree Experimental) ─
    # Treat both git repo_groups AND standalone workspaces as scopes
    scope_defs: list[dict[str, Any]] = []
    for rg in scan["repo_groups"]:
        scope_defs.append({
            "id": rg["name"],
            "label": rg["name"],
            "main_id": rg["main_id"],
            "worktree_ids": rg["worktree_ids"],
            "member_ids": rg["member_ids"],
        })
    for sid in scan["standalone_ids"]:
        ws = ws_map[sid]
        scope_defs.append({
            "id": sid,
            "label": ws["label"],
            "main_id": sid,
            "worktree_ids": [],
            "member_ids": [sid],
        })

    repo_scopes: list[dict[str, Any]] = []

    for sdef in scope_defs:
        scope_id = sdef["id"]
        main_ws = ws_map[sdef["main_id"]]
        wt_workspaces = [ws_map[wid] for wid in sdef["worktree_ids"] if wid in ws_map]
        repo_hub_dir = hub_root / "repos" / scope_id
        repo_hub_skills = _scan_hub_dir(repo_hub_dir)

        # Shared repo skills = union of repo_hub_skills + skills in main_ws across enabled tools
        shared_norms: set[str] = set(repo_hub_skills.keys())
        for tid in tool_ids:
            for sinfo in main_ws["tools"][tid]["skills"].values():
                if not sinfo["broken"]:
                    shared_norms.add(sinfo["norm"])

        shared_rows: list[dict[str, Any]] = []
        unconsolidated_repo_count = 0
        worktrees_missing_shared = 0

        for norm in sorted(shared_norms):
            hub_info = repo_hub_skills.get(norm)
            candidates = [{**hub_info, "_origin": "repo_hub", "_ws": scope_id}] if hub_info else []
            for mid in sdef["member_ids"]:
                mws = ws_map[mid]
                for tid in tool_ids:
                    for sinfo in mws["tools"][tid]["skills"].values():
                        if sinfo["norm"] == norm and not sinfo["broken"]:
                            candidates.append({**sinfo, "_origin": f"{mid}:{tid}", "_ws": mid})
            if not candidates:
                continue

            newest = max(candidates, key=lambda c: c["mtime"])
            canonical_md5 = hub_info["md5"] if hub_info else newest["md5"]
            in_hub = hub_info is not None
            is_git_tracked = any(
                main_ws["tools"][tid]["git"]["mode"] == "tracked"
                and any(s["norm"] == norm for s in main_ws["tools"][tid]["skills"].values())
                for tid in tool_ids
            )
            if not in_hub and not is_git_tracked:
                unconsolidated_repo_count += 1

            agent_cells = {}
            wt_drift_details: list[dict[str, str]] = []

            for tid in tool_ids:
                mslot = main_ws["tools"][tid]
                matches = [s for s in mslot["skills"].values() if s["norm"] == norm]
                sinfo = next((m for m in matches if m["name"] == norm), matches[0] if matches else None)
                if not sinfo:
                    agent_cells[tid] = {"state": "off", "git_tracked": mslot["git"]["mode"] == "tracked"}
                elif sinfo["broken"]:
                    agent_cells[tid] = {"state": "broken", "path": sinfo["path"]}
                else:
                    linked_to_hub = bool(
                        hub_info and (
                            (sinfo["is_symlink"] and sinfo["resolved_path"] == hub_info["resolved_path"])
                            or (sinfo.get("via_manifest") and sinfo["resolved_path"] == hub_info["resolved_path"])
                        )
                    )
                    outdated = sinfo["md5"] != canonical_md5
                    # Also check if all worktrees have this enabled skill!
                    missing_wts = []
                    newer_wts = []
                    for wtws in wt_workspaces:
                        wslot = wtws["tools"][tid]
                        wmatch = next((ws_s for ws_s in wslot["skills"].values() if ws_s["norm"] == norm and not ws_s["broken"]), None)
                        if not wmatch:
                            missing_wts.append(wtws["id"])
                        elif wmatch["md5"] != sinfo["md5"]:
                            if wmatch["mtime"] > sinfo["mtime"] + 2:
                                newer_wts.append(wtws["id"])
                            else:
                                missing_wts.append(wtws["id"])
                    if missing_wts:
                        worktrees_missing_shared += len(missing_wts)
                        wt_drift_details.append({"tool": tid, "missing_or_stale_wts": missing_wts})
                    if newer_wts:
                        wt_drift_details.append({"tool": tid, "newer_wts": newer_wts})

                    agent_cells[tid] = {
                        "state": "outdated" if (outdated or newer_wts) else "on",
                        "via": "git" if mslot["git"]["mode"] == "tracked" else ("manifest" if sinfo.get("via_manifest") else ("hub_link" if linked_to_hub else ("symlink" if sinfo["is_symlink"] else "local"))),
                        "linked_to_hub": linked_to_hub,
                        "md5": sinfo["md5"],
                        "mtime": sinfo["mtime"],
                        "mtime_iso": sinfo["mtime_iso"],
                        "path": sinfo["path"],
                        "missing_wt_count": len(missing_wts),
                        "newer_wts": newer_wts,
                    }

            # Check if shadowed/duplicated vs Global!
            in_global = norm in global_norms
            global_rel = None
            if in_global:
                g_row = next((gr for gr in global_rows if gr["norm"] == norm), None)
                if g_row:
                    if newest["md5"] == g_row["latest_md5"]:
                        global_rel = "same_as_global"
                    elif newest["mtime"] > g_row["latest_mtime"] + 2:
                        global_rel = "newer_than_global"
                    else:
                        global_rel = "older_than_global"

            shared_rows.append({
                "norm": norm,
                "description": (hub_info or newest)["description"],
                "in_hub": in_hub,
                "hub_md5": hub_info["md5"] if hub_info else None,
                "is_git_tracked": is_git_tracked,
                "latest_md5": newest["md5"],
                "latest_mtime": newest["mtime"],
                "latest_mtime_iso": newest["mtime_iso"],
                "latest_origin": newest["_origin"],
                "files_count": (hub_info or newest)["files_count"],
                "lines": (hub_info or newest)["lines"],
                "in_global": in_global,
                "global_rel": global_rel,
                "wt_drift": wt_drift_details,
                "agents": agent_cells,
            })

        # Experimental worktree-only skills: exist in >=1 worktree, NOT in shared_norms!
        exp_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for wtws in wt_workspaces:
            for tid in tool_ids:
                for sinfo in wtws["tools"][tid]["skills"].values():
                    if sinfo["broken"] or sinfo["norm"] in shared_norms:
                        continue
                    key = (wtws["id"], sinfo["norm"])
                    entry = exp_by_key.setdefault(key, {
                        "norm": sinfo["norm"],
                        "workspace": wtws["id"],
                        "workspace_label": wtws["label"],
                        "branch": wtws["branch"],
                        "description": sinfo["description"],
                        "mtime": sinfo["mtime"],
                        "mtime_iso": sinfo["mtime_iso"],
                        "md5": sinfo["md5"],
                        "lines": sinfo["lines"],
                        "files_count": sinfo["files_count"],
                        "in_global": sinfo["norm"] in global_norms,
                        "global_rel": None,
                        "tools": [],
                    })
                    entry["tools"].append({
                        "tool": tid,
                        "is_symlink": sinfo["is_symlink"],
                        "path": sinfo["path"],
                    })
                    if sinfo["mtime"] > entry["mtime"]:
                        entry["mtime"] = sinfo["mtime"]
                        entry["mtime_iso"] = sinfo["mtime_iso"]
                        entry["md5"] = sinfo["md5"]

        for exp in exp_by_key.values():
            if exp["in_global"]:
                g_row = next((gr for gr in global_rows if gr["norm"] == exp["norm"]), None)
                if g_row:
                    if exp["md5"] == g_row["latest_md5"]:
                        exp["global_rel"] = "same_as_global"
                    elif exp["mtime"] > g_row["latest_mtime"] + 2:
                        exp["global_rel"] = "newer_than_global"
                    else:
                        exp["global_rel"] = "older_than_global"

        experimental_rows = sorted(exp_by_key.values(), key=lambda x: (-x["mtime"], x["workspace"], x["norm"]))

        repo_scopes.append({
            "id": scope_id,
            "label": sdef["label"],
            "main_id": main_ws["id"],
            "main_path": main_ws["path"],
            "main_branch": main_ws["branch"],
            "is_git_tracked": any(main_ws["tools"][tid]["git"]["mode"] == "tracked" for tid in tool_ids),
            "worktrees": [
                {
                    "id": w["id"],
                    "label": w["label"],
                    "path": w["path"],
                    "branch": w["branch"],
                }
                for w in wt_workspaces
            ],
            "shared_skills": shared_rows,
            "experimental_skills": experimental_rows,
            "shared_count": len(shared_rows),
            "experimental_count": len(experimental_rows),
            "unconsolidated_count": unconsolidated_repo_count,
            "worktrees_missing_shared": worktrees_missing_shared,
        })

    # ── 3. Plain-Language Action Inbox (Only real decisions!) ─────────
    inbox: list[dict[str, Any]] = []

    # 3a. Cross-agent outdated copies in Global
    for grow in global_rows:
        outdated_tools = [tid for tid, cell in grow["agents"].items() if cell["state"] == "outdated"]
        if outdated_tools:
            iid = f"global_outdated:{grow['norm']}:{grow['latest_md5']}"
            if iid not in dismissed:
                inbox.append({
                    "id": iid,
                    "kind": "agent_update",
                    "severity": "amber",
                    "scope": "global",
                    "skill": grow["norm"],
                    "title": f"Global '{grow['norm']}' has copies with different content",
                    "title_zh": f"Global 技能 '{grow['norm']}' 的副本内容不一致",
                    "detail": f"Differs in: {', '.join(outdated_tools)}. Compare them, then choose which version every enabled agent should use.",
                    "detail_zh": f"{', '.join(outdated_tools)} 中的内容与其他副本不同，可先对比，再选择所有 agent 统一使用的版本。",
                    "actions": [
                        {"type": "diff_skill", "skill": grow["norm"]},
                        {"type": "sync_global_latest", "skill": grow["norm"], "tools": outdated_tools},
                    ],
                })

    # 3b. Worktree edits to Shared Repo skills OR unlinked worktrees
    for rscope in repo_scopes:
        for srow in rscope["shared_skills"]:
            newer_wts: list[str] = []
            for tid, cell in srow["agents"].items():
                newer_wts.extend(cell.get("newer_wts") or [])
            if newer_wts:
                wt_id = newer_wts[0]
                iid = f"wt_newer:{rscope['id']}:{srow['norm']}:{srow['latest_md5']}"
                if iid not in dismissed:
                    inbox.append({
                        "id": iid,
                        "kind": "wt_newer",
                        "severity": "green",
                        "scope": rscope["id"],
                        "skill": srow["norm"],
                        "title": f"'{srow['norm']}' was updated in worktree '{wt_id}'",
                        "title_zh": f"'{srow['norm']}' 在 worktree '{wt_id}' 中有更新改动",
                        "detail": f"Newer than main repo '{rscope['label']}' ({srow['latest_mtime_iso']}). Accept into shared repo skills?",
                        "detail_zh": f"比主仓 '{rscope['label']}' 更新 ({srow['latest_mtime_iso']})，是否采纳并共享给全部 worktree？",
                        "actions": [
                            {"type": "diff_skill", "skill": srow["norm"], "left": f"{rscope['main_id']}:{scan['primary_tool']}", "right": f"{wt_id}:{scan['primary_tool']}"},
                            {"type": "adopt_wt_update", "repo": rscope["id"], "skill": srow["norm"], "source_ws": wt_id},
                        ],
                    })

        if rscope["worktrees_missing_shared"] > 0 and rscope["worktrees"]:
            iid = f"wt_sync:{rscope['id']}:{rscope['worktrees_missing_shared']}"
            if iid not in dismissed:
                inbox.append({
                    "id": iid,
                    "kind": "wt_missing",
                    "severity": "blue",
                    "scope": rscope["id"],
                    "title": f"{len(rscope['worktrees'])} worktree(s) in '{rscope['label']}' not yet sharing all main repo skills",
                    "title_zh": f"仓库 '{rscope['label']}' 的 Worktree 尚未完整共享主仓技能",
                    "detail": f"{rscope['worktrees_missing_shared']} skill link(s) missing or stale across worktrees (experimental worktree skills will NOT be touched).",
                    "detail_zh": f"共缺 {rscope['worktrees_missing_shared']} 处主仓共享链接（同步不会影响 worktree 下的试验性技能）。",
                    "actions": [
                        {"type": "sync_repo_worktrees_shared", "repo": rscope["id"]},
                    ],
                })

        # 3c. Repo / Worktree copies shadowing a Global skill!
        stale_shadows: list[dict[str, str]] = []
        newer_than_global: list[dict[str, str]] = []
        for srow in rscope["shared_skills"]:
            if srow["global_rel"] in ("older_than_global", "same_as_global"):
                for tid, cell in srow["agents"].items():
                    if cell["state"] in ("on", "outdated"):
                        stale_shadows.append({"skill": srow["norm"], "workspace": rscope["main_id"], "tool": tid})
            elif srow["global_rel"] == "newer_than_global":
                newer_than_global.append({"skill": srow["norm"], "workspace": rscope["main_id"]})
        for exp in rscope["experimental_skills"]:
            if exp["global_rel"] in ("older_than_global", "same_as_global"):
                for tentry in exp["tools"]:
                    stale_shadows.append({"skill": exp["norm"], "workspace": exp["workspace"], "tool": tentry["tool"]})
            elif exp["global_rel"] == "newer_than_global":
                newer_than_global.append({"skill": exp["norm"], "workspace": exp["workspace"]})

        for nitem in newer_than_global:
            iid = f"local_newer_global:{nitem['workspace']}:{nitem['skill']}"
            if iid not in dismissed:
                inbox.append({
                    "id": iid,
                    "kind": "global_newer_in_wt",
                    "severity": "green",
                    "scope": rscope["id"],
                    "skill": nitem["skill"],
                    "title": f"Global skill '{nitem['skill']}' has newer edits in '{nitem['workspace']}'",
                    "title_zh": f"Global 技能 '{nitem['skill']}' 在 '{nitem['workspace']}' 中有更新版本",
                    "detail": "Pull these edits into Global (~/.skills) so all projects get the update?",
                    "detail_zh": "是否将该更新回拉合并至 Global，避免忘记在哪个 worktree 改过？",
                    "actions": [
                        {"type": "diff_skill", "skill": nitem["skill"]},
                        {"type": "graduate_to_global", "skill": nitem["skill"], "source_ws": nitem["workspace"], "clean_local": True},
                    ],
                })

        if stale_shadows:
            skills_preview = ", ".join(sorted({x["skill"] for x in stale_shadows})[:5])
            iid = f"stale_global_shadows:{rscope['id']}:{len(stale_shadows)}"
            if iid not in dismissed:
                inbox.append({
                    "id": iid,
                    "kind": "stale_shadow",
                    "severity": "amber",
                    "scope": rscope["id"],
                    "title": f"'{rscope['label']}' has {len(stale_shadows)} old/duplicate copy(ies) overriding Global ({skills_preview})",
                    "title_zh": f"'{rscope['label']}' 含 {len(stale_shadows)} 处旧版/重复副本覆盖了 Global ({skills_preview})",
                    "detail": "Removing stale local copies lets this repo cleanly inherit your latest Global skills.",
                    "detail_zh": "清理这些旧版局部副本后，该仓库及 worktree 将直接继承最新 Global 技能。",
                    "actions": [
                        {"type": "delete_batch", "items": stale_shadows},
                    ],
                })

    # 3d. Empty ghost leftover dirs
    total_ghosts = sum(
        len(slot.get("ghost_dirs", []))
        for w in scan["_raw_workspaces"]
        for slot in w["tools"].values()
    )
    if total_ghosts > 0 and f"ghosts:{total_ghosts}" not in dismissed:
        inbox.append({
            "id": f"ghosts:{total_ghosts}",
            "kind": "cleanup",
            "severity": "gray",
            "scope": "global",
            "title": f"{total_ghosts} empty/incomplete leftover folder(s) without SKILL.md",
            "title_zh": f"发现 {total_ghosts} 个缺少 SKILL.md 的残留空壳目录",
            "detail": "Left behind from earlier manual deletions; safe to clean up.",
            "detail_zh": "早期手动删除留下的空目录，可安全一键清理。",
            "actions": [{"type": "clean_ghosts"}],
        })

    pending_plan = _plan_consolidation(cfg, hub_root, global_rows, repo_scopes, scan)

    return {
        "hub_dir": str(global_hub_dir),
        "hub_exists": global_hub_dir.is_dir(),
        "pending_consolidate_count": len(pending_plan),
        "tools": tools,
        "all_tools": scan["all_tools"],
        "global_scope": {
            "id": "global",
            "label": "Global",
            "skill_count": len(global_rows),
            "unconsolidated_count": sum(1 for op in pending_plan if op.get("scope") == "global"),
            "skills": global_rows,
        },
        "repo_scopes": repo_scopes,
        "inbox": inbox,
        "all_discovered_workspaces": scan["all_discovered_workspaces"],
        "config": cfg,
    }


# ─── Direct 1-Click Switchboard Mutations ─────────────────────────────


def _ensure_skill_in_hub(hub_skill_dir: Path, source_dir: Path) -> None:
    """Ensure `hub_skill_dir` has the latest real files copied from `source_dir`."""
    src_real = source_dir.resolve()
    if hub_skill_dir.exists():
        if hub_skill_dir.resolve() == src_real:
            return
        cur_info = read_skill_entry(hub_skill_dir)
        src_info = read_skill_entry(src_real)
        if cur_info and src_info and not cur_info["broken"] and cur_info["md5"] == src_info["md5"]:
            return
    _replace_with_copy(src_real, hub_skill_dir)


def _find_skill_in_workspace(scan: dict[str, Any], ws_id: str, skill_norm: str) -> Path | None:
    """Resolved directory of `skill_norm` in workspace `ws_id` (first enabled tool that has it)."""
    ws = next((w for w in scan["_raw_workspaces"] if w["id"] == ws_id), None)
    if not ws:
        return None
    for slot in ws["tools"].values():
        for s in slot["skills"].values():
            if s["norm"] == skill_norm and not s["broken"]:
                return Path(s["resolved_path"])
    return None


def _skill_copies(
    scan: dict[str, Any],
    hub_skill_dir: Path,
    skill_norm: str,
    slots: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Non-broken copies of `skill_norm`: the Hub copy (if any) plus the copies in `slots` [(ws_id, tool_id)]."""
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    copies: list[dict[str, Any]] = []
    if hub_skill_dir.is_dir():
        h = read_skill_entry(hub_skill_dir)
        if h and not h["broken"]:
            copies.append({"md5": h["md5"], "path": str(hub_skill_dir.resolve()), "mtime": h["mtime"],
                           "mtime_iso": h["mtime_iso"], "location": "hub"})
    for wid, tid in slots:
        slot = ws_map.get(wid, {}).get("tools", {}).get(tid)
        if not slot:
            continue
        for s in slot["skills"].values():
            if s["norm"] == skill_norm and not s["broken"]:
                copies.append({"md5": s["md5"], "path": s["resolved_path"], "mtime": s["mtime"],
                               "mtime_iso": s["mtime_iso"], "location": f"{wid}:{tid}"})
    return copies


def _content_variants(copies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group copies by content (md5), newest first. The Hub copy, when present, names its group's path."""
    by_md5: dict[str, dict[str, Any]] = {}
    for c in copies:
        v = by_md5.setdefault(c["md5"], {"md5": c["md5"], "path": c["path"], "mtime": c["mtime"],
                                         "mtime_iso": c["mtime_iso"], "locations": []})
        v["locations"].append(c["location"])
        if c["mtime"] > v["mtime"]:
            v["mtime"], v["mtime_iso"] = c["mtime"], c["mtime_iso"]
    return sorted(by_md5.values(), key=lambda v: -v["mtime"])


def _resolve_source(
    scan: dict[str, Any],
    hub_skill_dir: Path,
    skill_norm: str,
    slots: list[tuple[str, str]],
    chosen_path: str | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Decide which content of `skill_norm` the Hub should hold, looking at the Hub copy and `slots`.

    Returns (source, None) when there is one answer, (None, conflict) when the copies differ and no
    valid `chosen_path` says which one wins, and (None, None) when no copy exists. Modification
    times are never used to decide: git checkout, clone and unzip all reset them.
    """
    variants = _content_variants(_skill_copies(scan, hub_skill_dir, skill_norm, slots))
    if not variants:
        return None, None
    if chosen_path:
        for v in variants:
            if v["path"] == chosen_path:
                return Path(v["path"]), None
    elif len(variants) == 1:
        return Path(variants[0]["path"]), None
    return None, {"skill": skill_norm, "variants": variants}


def _activate_agent_slot(
    ws: dict[str, Any],
    tool_cfg: dict[str, Any],
    hub_skill_dir: Path,
    skill_norm: str,
    use_manifest_for_global_agy: bool,
) -> str:
    """Enable `skill_norm` for one (workspace, tool) slot."""
    tid = tool_cfg["id"]
    slot = ws["tools"][tid]

    # Global Antigravity -> clean `skills.json` `include_only` mount!
    if use_manifest_for_global_agy and ws["id"] == "global" and tool_cfg.get("global_manifest"):
        mf_path = Path(tool_cfg["global_manifest"]).expanduser()
        # Also remove any stale duplicate folder inside ~/.gemini/config/skills/<norm> so Hub is single truth
        direct_dir = Path(slot["path"]) / skill_norm
        if direct_dir.exists() or direct_dir.is_symlink():
            _safe_remove_entry(direct_dir)
        _update_manifest_for_skill(mf_path, hub_skill_dir.parent, skill_norm, enable=True)
        return "mounted_skills_json"

    target_dir = Path(slot["path"]) / skill_norm
    # Clean any non-kebab duplicate variant in same slot
    for s in slot["skills"].values():
        if s["norm"] == skill_norm and s["name"] != skill_norm:
            vpath = Path(s["path"])
            _safe_remove_entry(vpath)

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    # If git-tracked repo, copy real files instead of symlink
    if slot["git"]["mode"] == "tracked":
        if not (target_dir.exists() and not target_dir.is_symlink() and target_dir.resolve() == hub_skill_dir.resolve()):
            _replace_with_copy(hub_skill_dir.resolve(), target_dir)
        return "copied_git_tracked"

    # Symlink to canonical Hub directory!
    hub_abs = str(hub_skill_dir.resolve())
    if target_dir.is_symlink() and os.readlink(target_dir) == hub_abs:
        return "already_linked"
    _safe_remove_entry(target_dir)
    target_dir.symlink_to(hub_abs)
    return "linked_to_hub"


def _deactivate_agent_slot(
    ws: dict[str, Any],
    tool_cfg: dict[str, Any],
    hub_dir: Path,
    skill_norm: str,
) -> str:
    """Disable `skill_norm` on one (workspace, tool) slot without deleting Hub canonical copy."""
    tid = tool_cfg["id"]
    slot = ws["tools"][tid]

    if ws["id"] == "global" and tool_cfg.get("global_manifest"):
        mf_path = Path(tool_cfg["global_manifest"]).expanduser()
        if mf_path.is_file():
            _update_manifest_for_skill(mf_path, hub_dir, skill_norm, enable=False)

    removed = False
    for s in slot["skills"].values():
        if s["norm"] == skill_norm and not s.get("via_manifest"):
            p = Path(s["path"])
            _safe_remove_entry(p)
            removed = True
    return "disabled" if removed or (ws["id"] == "global" and tool_cfg.get("global_manifest")) else "already_off"


def toggle_agent_skill(
    store: ConfigStore,
    scope: str,
    skill_norm: str,
    tool_id: str,
    enable: bool,
    source_path: str | None = None,
) -> dict[str, Any]:
    """1-click toggle: turn `skill_norm` ON/Update or OFF for `tool_id` in `global` or a `<repo_scope>`.

    The Hub copy is made sure of BEFORE any agent folder is linked or unlinked, so turning off the
    last agent never loses the skill, and an automatic rollback snapshot is recorded first.

    If the copies involved differ (the Hub copy vs. the agent folders being replaced or removed, or,
    with no Hub copy yet, any copies in the scope), nothing is changed and the result carries
    `conflict` with the variants; call again with `source_path` set to the chosen variant's path.
    """
    cfg = store.load()
    tool_cfg = cfg["tools"].get(tool_id)
    if not tool_cfg:
        return {"error": f"Unknown tool '{tool_id}'"}

    skill_norm = norm_skill_name(skill_norm)
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    hub_root = store.hub_dir(cfg)

    if scope == "global":
        hub_dir = hub_root / "global"
        scope_ws_ids = ["global"]
    else:
        rg = next((g for g in scan["repo_groups"] if g["name"] == scope), None)
        if rg:
            scope_ws_ids = rg["member_ids"]
        elif scope in ws_map:
            scope_ws_ids = [scope]
        else:
            return {"error": f"Scope '{scope}' not found"}
        hub_dir = hub_root / "repos" / scope
    target_ws_list = [ws_map[wid] for wid in scope_ws_ids if wid in ws_map]
    hub_skill_dir = hub_dir / skill_norm

    # With a Hub copy, only the folders this toggle replaces/removes can disagree with it; without one,
    # the Hub is about to be filled, so every copy in the scope counts.
    if hub_skill_dir.is_dir():
        slots = [(ws["id"], tool_id) for ws in target_ws_list]
    else:
        slots = [(ws["id"], tid) for ws in target_ws_list for tid in ws["tools"]]
    best_src, conflict = _resolve_source(scan, hub_skill_dir, skill_norm, slots, chosen_path=source_path)
    if conflict:
        return {
            "error": f"'{skill_norm}' has {len(conflict['variants'])} different versions; choose which one to keep",
            "conflict": {**conflict, "scope": scope, "tool": tool_id, "enable": enable},
        }
    if best_src is None:
        return {"error": f"Skill '{skill_norm}' not found in scope '{scope}'"}

    # Collect paths that may change so BackupManager creates a restorable snapshot first.
    candidate_backups: list[Path] = [hub_skill_dir]
    for ws in target_ws_list:
        slot = ws["tools"].get(tool_id)
        if slot:
            candidate_backups.append(Path(slot["path"]) / skill_norm)
            for s in slot["skills"].values():
                if s["norm"] == skill_norm and not s.get("via_manifest"):
                    candidate_backups.append(Path(s["path"]))
        if ws["id"] == "global" and tool_cfg.get("global_manifest"):
            candidate_backups.append(Path(tool_cfg["global_manifest"]).expanduser())

    snap = BackupManager(store).create_snapshot(
        f"Toggle {skill_norm} {'ON' if enable else 'OFF'} on {tool_id} ({scope})",
        candidate_backups,
    )

    # Git-tracked repos keep real files and need no Hub copy when switching off.
    is_any_git_tracked = any(
        ws["tools"].get(tool_id, {}).get("git", {}).get("mode") == "tracked" for ws in target_ws_list
    )
    if not is_any_git_tracked or enable:
        _ensure_skill_in_hub(hub_skill_dir, best_src)

    actions_done = []
    for ws in target_ws_list:
        if enable:
            status = _activate_agent_slot(
                ws, tool_cfg, hub_skill_dir, skill_norm, use_manifest_for_global_agy=True
            )
        else:
            status = _deactivate_agent_slot(ws, tool_cfg, hub_dir, skill_norm)
        actions_done.append({"workspace": ws["id"], "tool": tool_id, "status": status})

    return {
        "ok": True,
        "scope": scope,
        "skill": skill_norm,
        "tool": tool_id,
        "enabled": enable,
        "snapshot_id": snap["id"],
        "actions": actions_done,
    }


def _managed_global_agent_dirs(cfg: dict[str, Any]) -> set[str]:
    dirs: set[str] = set()
    for t in cfg.get("tools", {}).values():
        gd = t.get("global_dir")
        if gd:
            try:
                dirs.add(str(Path(gd).expanduser().resolve()))
            except OSError:
                pass
    return dirs


def _has_legacy_manifest_entries(mf_path: Path, managed_dirs: set[str]) -> bool:
    if not mf_path.is_file():
        return False
    data = _read_skills_json(mf_path)
    for e in data.get("entries") or []:
        if isinstance(e, dict) and e.get("path"):
            try:
                rp = str(Path(str(e["path"])).expanduser().resolve())
                if rp in managed_dirs:
                    return True
            except OSError:
                pass
    return False


def _prune_legacy_manifest_entries(mf_path: Path, managed_dirs: set[str]) -> None:
    if not mf_path.is_file():
        return
    data = _read_skills_json(mf_path)
    entries = [
        e for e in (data.get("entries") or [])
        if not (
            isinstance(e, dict)
            and e.get("path")
            and str(Path(str(e["path"])).expanduser().resolve()) in managed_dirs
        )
    ]
    if entries or data.get("inherits"):
        data["entries"] = entries
        _write_skills_json(mf_path, data)
    else:
        mf_path.unlink()


def consolidation_choice_key(scope: str, skill_norm: str) -> str:
    """Key under which the client sends its pick for a conflicted skill (`choices` in consolidate_to_hub)."""
    return f"{scope}||{skill_norm}"


def _plan_consolidation(
    cfg: dict[str, Any],
    hub_root: Path,
    global_rows: list[dict[str, Any]],
    repo_scopes: list[dict[str, Any]],
    scan: dict[str, Any],
    scope: str = "all",
    choices: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Compute an exact, idempotent consolidation plan across Global and/or Repo scopes.

    A skill whose copies differ becomes a single `conflict` op (listing the variants) unless
    `choices` names one of them; no other op is planned for it until then.
    """
    choices = choices or {}
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    tools_by_id = {t["id"]: t for t in scan["tools"]}
    managed_global_dirs = _managed_global_agent_dirs(cfg)
    planned: list[dict[str, Any]] = []

    def resolve(scope_id: str, hub_skill_dir: Path, norm: str, slots: list[tuple[str, str]]) -> dict[str, Any] | None:
        """Source info for `norm`, or None after planning a conflict (or when no copy exists)."""
        key = consolidation_choice_key(scope_id, norm)
        src, conflict = _resolve_source(scan, hub_skill_dir, norm, slots, chosen_path=choices.get(key))
        if conflict:
            planned.append({
                "action": "conflict",
                "scope": scope_id,
                "skill": norm,
                "choice_key": key,
                "variants": conflict["variants"],
                "reason": "copies_differ_choose_one",
            })
            return None
        if src is None:
            return None
        info = read_skill_entry(src)
        return {"path": src, "md5": info["md5"] if info else None}

    # 1. Global consolidation
    if scope in ("all", "global"):
        g_ws = ws_map["global"]
        g_hub_dir = hub_root / "global"
        for grow in global_rows:
            norm = grow["norm"]
            hub_skill_dir = g_hub_dir / norm
            # Every agent copy in Global gets linked to the Hub, so all of them must agree.
            src = resolve("global", hub_skill_dir, norm, [("global", tid) for tid in grow["agents"]])
            if not src:
                continue
            if not grow["in_hub"] or src["md5"] != grow.get("hub_md5"):
                planned.append({
                    "action": "hub_store",
                    "scope": "global",
                    "skill": norm,
                    "source_path": str(src["path"]),
                    "target_path": str(hub_skill_dir),
                    "reason": "consolidate_latest_to_global_hub",
                })
            for tid, cell in grow["agents"].items():
                if cell["state"] in ("on", "outdated") and not cell.get("linked_to_hub"):
                    tcfg = tools_by_id[tid]
                    if tid == "gemini" and tcfg.get("global_manifest"):
                        planned.append({
                            "action": "mount_skills_json",
                            "scope": "global",
                            "skill": norm,
                            "workspace": "global",
                            "tool": tid,
                            "target_path": str(Path(tcfg["global_manifest"]).expanduser()),
                            "symlink_target": str(hub_skill_dir),
                            "reason": "register_in_skills_json",
                        })
                    else:
                        planned.append({
                            "action": "symlink_skill",
                            "scope": "global",
                            "skill": norm,
                            "workspace": "global",
                            "tool": tid,
                            "source": "hub:global",
                            "target": f"global:{tid}",
                            "target_path": str(Path(g_ws["tools"][tid]["path"]) / norm),
                            "symlink_target": str(hub_skill_dir),
                            "reason": "link_agent_to_global_hub",
                        })

        # Check if ~/.gemini/config/skills.json still has a legacy entry like ~/.claude/skills
        g_agy = tools_by_id.get("gemini")
        if g_agy and g_agy.get("global_manifest"):
            mf_path = Path(g_agy["global_manifest"]).expanduser()
            if _has_legacy_manifest_entries(mf_path, managed_global_dirs):
                planned.append({
                    "action": "clean_skills_json",
                    "scope": "global",
                    "skill": "skills.json",
                    "tool": "gemini",
                    "target_path": str(mf_path),
                    "reason": "remove_legacy_agent_dir_mount_from_skills_json",
                })

    # 2. Repo + Worktrees consolidation
    for rscope in repo_scopes:
        if scope not in ("all", rscope["id"]) or rscope["is_git_tracked"]:
            continue
        repo_id = rscope["id"]
        repo_hub_dir = hub_root / "repos" / repo_id
        member_ids = [rscope["main_id"]] + [w["id"] for w in rscope["worktrees"]]

        for srow in rscope["shared_skills"]:
            norm = srow["norm"]
            hub_skill_dir = repo_hub_dir / norm
            enabled_tids = [tid for tid, cell in srow["agents"].items() if cell["state"] in ("on", "outdated")]
            # Every (member, enabled tool) slot ends up pointing at the Hub copy, so all of them must agree.
            src = resolve(repo_id, hub_skill_dir, norm, [(wid, tid) for wid in member_ids for tid in enabled_tids])
            if not src:
                continue

            if not srow["in_hub"] or src["md5"] != srow.get("hub_md5"):
                planned.append({
                    "action": "hub_store",
                    "scope": repo_id,
                    "skill": norm,
                    "source_path": str(src["path"]),
                    "target_path": str(hub_skill_dir),
                    "reason": f"consolidate_to_repo_hub({repo_id})",
                })
            for tid in enabled_tids:
                for wid in member_ids:
                    slot = ws_map[wid]["tools"][tid]
                    existing = next((s for s in slot["skills"].values() if s["norm"] == norm and not s["broken"]), None)
                    if slot["git"]["mode"] == "tracked":
                        already_ok = bool(existing and existing["md5"] == src["md5"])
                    else:
                        already_ok = bool(
                            existing
                            and existing["is_symlink"]
                            and hub_skill_dir.exists()
                            and Path(existing["path"]).resolve() == hub_skill_dir.resolve()
                        )
                    if not already_ok:
                        planned.append({
                            "action": "symlink_skill",
                            "scope": repo_id,
                            "skill": norm,
                            "workspace": wid,
                            "tool": tid,
                            "source": f"hub:{repo_id}",
                            "target": f"{wid}:{tid}",
                            "target_path": str(Path(slot["path"]) / norm),
                            "symlink_target": str(hub_skill_dir),
                            "reason": "share_repo_skill_across_worktree",
                        })

    return planned


def consolidate_to_hub(
    store: ConfigStore,
    scope: str = "all",
    dry_run: bool = True,
    choices: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Consolidate scattered Global and/or Repo skills into the `~/.skills/` Hub,
    preserving each agent's current ON/OFF state, linking worktrees to the repo's shared skills,
    and leaving worktree experimental skills untouched.

    Skills whose copies differ are returned as `conflict` ops; pass `choices`
    ({choice_key: variant path}) to resolve them. Unresolved conflicts are skipped when applying.
    """
    from .restore import create_full_backup_bundle

    cfg = store.load()
    hub_root = store.hub_dir(cfg)
    sb = build_switchboard(store)
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    tools_by_id = {t["id"]: t for t in scan["tools"]}

    planned = _plan_consolidation(
        cfg, hub_root, sb["global_scope"]["skills"], sb["repo_scopes"], scan, scope=scope, choices=choices
    )
    conflicts = [op for op in planned if op["action"] == "conflict"]
    actionable = [op for op in planned if op["action"] != "conflict"]

    if dry_run or not actionable:
        return {
            "ok": True,
            "dry_run": dry_run,
            "actionable_count": len(actionable),
            "conflict_count": len(conflicts),
            "skipped_count": 0 if dry_run else len(conflicts),
            "results": planned,
        }

    # Create a full standalone recovery bundle BEFORE touching anything, then run the plan in order
    # (each skill's hub_store comes before the links that point at it).
    bundle = create_full_backup_bundle(store, label=f"pre-consolidate-{scope}")
    for op in actionable:
        action = op["action"]
        if action == "hub_store":
            _ensure_skill_in_hub(Path(op["target_path"]), Path(op["source_path"]))
        elif action in ("symlink_skill", "mount_skills_json"):
            _activate_agent_slot(
                ws_map[op["workspace"]], tools_by_id[op["tool"]], Path(op["symlink_target"]), op["skill"],
                use_manifest_for_global_agy=True,
            )
        elif action == "clean_skills_json":
            _prune_legacy_manifest_entries(Path(op["target_path"]), _managed_global_agent_dirs(cfg))

    return {
        "ok": True,
        "dry_run": False,
        "actionable_count": len(actionable),
        "conflict_count": len(conflicts),
        "skipped_count": len(conflicts),
        "backup_bundle_id": bundle["id"],
        "restore_script": bundle["restore_script"],
        "results": planned,
    }


def _slot_skill_paths(slot: dict[str, Any], skill_norm: str) -> list[Path]:
    """Every path `_activate_agent_slot` may replace in `slot`, old spellings (`api_create`) included."""
    paths = [Path(slot["path"]) / skill_norm]
    paths += [Path(s["path"]) for s in slot["skills"].values() if s["norm"] == skill_norm and not s.get("via_manifest")]
    return paths


def _split_project_copies(
    scan: dict[str, Any], hub_root: Path, skill_norm: str, promoted_md5: str
) -> tuple[list[Path], list[str]]:
    """Project copies of a skill being promoted to Global: (redundant paths, locations to keep).

    Only copies identical to the promoted content are redundant. Another repo may use the same name for
    a skill of its own; that one, its Hub copy and the links to it all stay.
    """
    redundant: list[Path] = []
    kept: list[str] = []
    for ws in scan["_raw_workspaces"]:
        if ws["id"] == "global":
            continue
        for tid, slot in ws["tools"].items():
            for s in slot["skills"].values():
                if s["norm"] != skill_norm or s.get("via_manifest"):
                    continue
                if s["broken"] or s["md5"] == promoted_md5:
                    redundant.append(Path(s["path"]))
                else:
                    kept.append(f"{ws['id']}:{tid}")
    for scope in [g["name"] for g in scan["repo_groups"]] + list(scan["standalone_ids"]):
        hub_copy = hub_root / "repos" / scope / skill_norm
        info = read_skill_entry(hub_copy)
        if info and (info["broken"] or info["md5"] == promoted_md5):
            redundant.append(hub_copy)
    return redundant, kept


def graduate_skill(
    store: ConfigStore,
    skill_norm: str,
    source_ws: str,
    target_scope: str,
    enable_tools: list[str] | None = None,
    clean_local: bool = True,
) -> dict[str, Any]:
    """Graduate a worktree experimental skill (or repo skill) to:
      - `target_scope == '<repo_id>'`: Repo Shared (links across Main + all Worktrees of that repo!)
      - `target_scope == 'global'`:    Global Hub (`~/.skills/<name>`, enables selected tools; if requested, removes the
        project copies identical to it and reports the differing ones in `kept_copies`)
    """
    cfg = store.load()
    hub_root = store.hub_dir(cfg)
    skill_norm = norm_skill_name(skill_norm)
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    tools_by_id = {t["id"]: t for t in scan["tools"]}

    if source_ws not in ws_map:
        return {"error": f"Workspace '{source_ws}' not found"}

    src_dir = _find_skill_in_workspace(scan, source_ws, skill_norm)
    if not src_dir:
        return {"error": f"Skill '{skill_norm}' not found in '{source_ws}'"}

    # Determine which tools had it in source_ws if enable_tools not specified
    if not enable_tools:
        enable_tools = [
            tid for tid, slot in ws_map[source_ws]["tools"].items()
            if any(s["norm"] == skill_norm and not s["broken"] for s in slot["skills"].values())
        ] or [scan["primary_tool"]]

    redundant: list[Path] = []
    kept: list[str] = []
    if target_scope == "global" and clean_local:
        redundant, kept = _split_project_copies(scan, hub_root, skill_norm, read_skill_entry(src_dir)["md5"])

    backup_candidates: list[Path] = list(redundant)
    if target_scope == "global":
        hub_skill_dir = hub_root / "global" / skill_norm
        backup_candidates.append(hub_skill_dir)
        g_ws = ws_map["global"]
        for tid in enable_tools:
            if tid in g_ws["tools"]:
                backup_candidates.extend(_slot_skill_paths(g_ws["tools"][tid], skill_norm))
            if tools_by_id.get(tid, {}).get("global_manifest"):
                backup_candidates.append(Path(tools_by_id[tid]["global_manifest"]).expanduser())
    else:
        rg = next((g for g in scan["repo_groups"] if g["name"] == target_scope), None)
        member_ids = rg["member_ids"] if rg else ([target_scope] if target_scope in ws_map else [])
        if not member_ids:
            return {"error": f"Target repo scope '{target_scope}' not found"}
        hub_skill_dir = hub_root / "repos" / target_scope / skill_norm
        backup_candidates.append(hub_skill_dir)
        for wid in member_ids:
            for tid in enable_tools:
                if tid in ws_map[wid]["tools"]:
                    backup_candidates.extend(_slot_skill_paths(ws_map[wid]["tools"][tid], skill_norm))

    snap = BackupManager(store).create_snapshot(
        f"Graduate {skill_norm} from {source_ws} -> {target_scope}",
        backup_candidates,
    )

    _ensure_skill_in_hub(hub_skill_dir, src_dir)

    if target_scope == "global":
        g_ws = ws_map["global"]
        for tid in enable_tools:
            if tid in tools_by_id:
                _activate_agent_slot(
                    g_ws, tools_by_id[tid], hub_skill_dir, skill_norm, use_manifest_for_global_agy=True
                )
        for p in redundant:
            _safe_remove_entry(p)
    else:
        rg = next((g for g in scan["repo_groups"] if g["name"] == target_scope), None)
        member_ids = rg["member_ids"] if rg else [target_scope]
        for wid in member_ids:
            for tid in enable_tools:
                if tid in tools_by_id:
                    _activate_agent_slot(
                        ws_map[wid], tools_by_id[tid], hub_skill_dir, skill_norm, use_manifest_for_global_agy=False
                    )

    return {
        "ok": True,
        "skill": skill_norm,
        "target_scope": target_scope,
        "kept_copies": kept,
        "snapshot_id": snap["id"],
    }


def graduate_skills_batch(
    store: ConfigStore,
    items: list[dict[str, Any]],
    target_scope: str,
    clean_local: bool = True,
) -> dict[str, Any]:
    """Batch graduate multiple experimental skills to Repo Shared or Global in ONE atomic snapshot."""
    if not items:
        return {"error": "No skills selected"}

    cfg = store.load()
    hub_root = store.hub_dir(cfg)
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    tools_by_id = {t["id"]: t for t in scan["tools"]}

    # Deduplicate by skill norm (if selected from 2 worktrees, pick newest copy as winner)
    resolved_items: dict[str, dict[str, Any]] = {}
    for raw in items:
        snorm = norm_skill_name(str(raw.get("skill", "")))
        sws = str(raw.get("source_ws", ""))
        if not snorm or sws not in ws_map:
            continue
        src_dir = _find_skill_in_workspace(scan, sws, snorm)
        if not src_dir:
            continue
        sinfo = read_skill_entry(src_dir)
        mt = sinfo["mtime"] if sinfo else 0.0
        enable_tools = [
            tid for tid, slot in ws_map[sws]["tools"].items()
            if any(s["norm"] == snorm and not s["broken"] for s in slot["skills"].values())
        ] or [scan["primary_tool"]]
        prev = resolved_items.get(snorm)
        if prev is None or mt > prev["mtime"]:
            resolved_items[snorm] = {
                "norm": snorm,
                "source_ws": sws,
                "src_dir": src_dir,
                "md5": sinfo["md5"] if sinfo else "",
                "mtime": mt,
                "enable_tools": sorted(set((prev["enable_tools"] if prev else []) + enable_tools)),
            }

    if not resolved_items:
        return {"error": "None of the selected skills could be found"}

    if target_scope != "global":
        rg = next((g for g in scan["repo_groups"] if g["name"] == target_scope), None)
        member_ids = rg["member_ids"] if rg else ([target_scope] if target_scope in ws_map else [])
        if not member_ids:
            return {"error": f"Target repo scope '{target_scope}' not found"}
    else:
        member_ids = ["global"]

    # Collect ALL affected paths across the batch for ONE atomic rollback snapshot
    backup_candidates: list[Path] = []
    kept: list[str] = []
    for entry in resolved_items.values():
        snorm = entry["norm"]
        entry["redundant"] = []
        if target_scope == "global":
            if clean_local:
                entry["redundant"], entry_kept = _split_project_copies(scan, hub_root, snorm, entry["md5"])
                backup_candidates.extend(entry["redundant"])
                kept.extend(f"{snorm} @ {loc}" for loc in entry_kept)
            backup_candidates.append(hub_root / "global" / snorm)
            g_ws = ws_map["global"]
            for tid in entry["enable_tools"]:
                if tid in g_ws["tools"]:
                    backup_candidates.extend(_slot_skill_paths(g_ws["tools"][tid], snorm))
                if tools_by_id.get(tid, {}).get("global_manifest"):
                    backup_candidates.append(Path(tools_by_id[tid]["global_manifest"]).expanduser())
        else:
            backup_candidates.append(hub_root / "repos" / target_scope / snorm)
            for wid in member_ids:
                for tid in entry["enable_tools"]:
                    if tid in ws_map[wid]["tools"]:
                        backup_candidates.extend(_slot_skill_paths(ws_map[wid]["tools"][tid], snorm))

    snap = BackupManager(store).create_snapshot(
        f"Batch graduate {len(resolved_items)} skill(s) -> {target_scope}",
        backup_candidates,
    )

    for entry in resolved_items.values():
        snorm = entry["norm"]
        if target_scope == "global":
            hub_skill_dir = hub_root / "global" / snorm
            _ensure_skill_in_hub(hub_skill_dir, entry["src_dir"])
            g_ws = ws_map["global"]
            for tid in entry["enable_tools"]:
                if tid in tools_by_id:
                    _activate_agent_slot(
                        g_ws, tools_by_id[tid], hub_skill_dir, snorm, use_manifest_for_global_agy=True
                    )
            for p in entry["redundant"]:
                _safe_remove_entry(p)
        else:
            hub_skill_dir = hub_root / "repos" / target_scope / snorm
            _ensure_skill_in_hub(hub_skill_dir, entry["src_dir"])
            for wid in member_ids:
                for tid in entry["enable_tools"]:
                    if tid in tools_by_id:
                        _activate_agent_slot(
                            ws_map[wid], tools_by_id[tid], hub_skill_dir, snorm, use_manifest_for_global_agy=False
                        )

    return {
        "ok": True,
        "count": len(resolved_items),
        "skills": sorted(resolved_items.keys()),
        "target_scope": target_scope,
        "kept_copies": kept,
        "snapshot_id": snap["id"],
    }


def sync_shared_to_all_worktrees(store: ConfigStore, repo_scope: str) -> dict[str, Any]:
    """Ensure all worktrees of `repo_scope` share every enabled Main Repo skill (without touching experimental skills)."""
    return consolidate_to_hub(store, scope=repo_scope, dry_run=False)


def delete_scope_skill(store: ConfigStore, scope: str, skill_norm: str) -> dict[str, Any]:
    """Delete a skill completely from `scope` (Hub + all enabled agents in that scope, backed up first)."""
    cfg = store.load()
    hub_root = store.hub_dir(cfg)
    skill_norm = norm_skill_name(skill_norm)
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    tools_by_id = {t["id"]: t for t in scan["tools"]}

    if scope == "global":
        hub_dir = hub_root / "global"
        member_ids = ["global"]
    else:
        rg = next((g for g in scan["repo_groups"] if g["name"] == scope), None)
        member_ids = rg["member_ids"] if rg else ([scope] if scope in ws_map else [])
        if not member_ids:
            return {"error": f"Scope '{scope}' not found"}
        hub_dir = hub_root / "repos" / scope

    hub_skill_dir = hub_dir / skill_norm
    backup_paths: list[Path] = [hub_skill_dir]
    for wid in member_ids:
        ws = ws_map[wid]
        for tid, slot in ws["tools"].items():
            for s in slot["skills"].values():
                if s["norm"] == skill_norm and not s.get("via_manifest"):
                    backup_paths.append(Path(s["path"]))
            if wid == "global" and tools_by_id.get(tid, {}).get("global_manifest"):
                backup_paths.append(Path(tools_by_id[tid]["global_manifest"]).expanduser())

    snap = BackupManager(store).create_snapshot(f"Delete {skill_norm} from {scope}", backup_paths)
    for wid in member_ids:
        ws = ws_map[wid]
        for tid in list(ws["tools"].keys()):
            _deactivate_agent_slot(ws, tools_by_id[tid], hub_dir, skill_norm)
    _safe_remove_entry(hub_skill_dir)
    return {"ok": True, "scope": scope, "skill": skill_norm, "snapshot_id": snap["id"]}

