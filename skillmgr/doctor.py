"""Health diagnostics (Doctor) for multi-project, multi-worktree, multi-tool skills."""

from __future__ import annotations

from typing import Any

from .config import ConfigStore
from .scanner import scan_all


def run_doctor(store: ConfigStore, scan_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Audit skills across all workspaces & tools and produce actionable issue items (EN + ZH)."""
    scan = scan_data or scan_all(store, include_content=False)
    workspaces = scan["_raw_workspaces"]
    primary_tool = scan["primary_tool"]
    enabled_tools = [t["id"] for t in scan["tools"]]
    ws_map = {w["id"]: w for w in workspaces}

    issues: list[dict[str, Any]] = []

    # 1. Broken symlinks
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for sinfo in slot["skills"].values():
                if sinfo["broken"]:
                    issues.append({
                        "id": f"broken:{ws['id']}:{tid}:{sinfo['name']}",
                        "severity": "error",
                        "category": "broken_symlink",
                        "title": f"Broken symlink: {sinfo['name']}",
                        "detail": f"{ws['label']} ({tid}) points to missing target {sinfo['symlink_target']}",
                        "title_zh": f"失效软链: {sinfo['name']}",
                        "detail_zh": f"{ws['label']} ({tid}) 指向不存在的路径 {sinfo['symlink_target']}",
                        "workspace": ws["id"],
                        "tool": tid,
                        "skill": sinfo["norm"],
                        "fix_action": {"type": "clean_broken_symlinks"},
                    })

    # 1b. Ghost / incomplete skill directories (missing SKILL.md)
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            ghosts = slot.get("ghost_dirs", [])
            if ghosts:
                names = [g["name"] for g in ghosts]
                sample_en = ", ".join(names[:6]) + (f" (+{len(names) - 6} more)" if len(names) > 6 else "")
                sample_zh = ", ".join(names[:6]) + (f" 等 {len(names)} 个" if len(names) > 6 else "")
                issues.append({
                    "id": f"ghost_dirs:{ws['id']}:{tid}",
                    "severity": "warning",
                    "category": "ghost_dir",
                    "title": f"Incomplete skill dirs: {ws['label']} ({tid}) has {len(ghosts)} dir(s) without SKILL.md",
                    "detail": f"Missing SKILL.md so agents ignore them (likely old cleanup leftovers): {sample_en}",
                    "title_zh": f"空壳/残缺目录: {ws['label']} ({tid}) 含 {len(ghosts)} 个无 SKILL.md 的目录",
                    "detail_zh": f"这些目录缺少 SKILL.md，不会被工具加载（可能是旧清理残留）: {sample_zh}",
                    "workspace": ws["id"],
                    "tool": tid,
                    "ghost_names": names,
                    "fix_action": {"type": "clean_ghost_dirs", "workspace": ws["id"], "tool": tid},
                })

    # 2. Same-dir duplicate shadowing & cross-workspace naming inconsistencies
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for dup in slot["same_dir_duplicates"]:
                issues.append({
                    "id": f"same_dir_dup:{ws['id']}:{tid}:{dup['norm']}",
                    "severity": "error",
                    "category": "naming",
                    "title": f"Same-directory naming conflict: {dup['norm']}",
                    "detail": f"{ws['label']} ({tid}) contains both {', '.join(dup['names'])}, which may load a stale copy",
                    "title_zh": f"同目录重名冲突: {dup['norm']}",
                    "detail_zh": f"{ws['label']} ({tid}) 同时存在 {', '.join(dup['names'])}，容易导致工具加载旧版本",
                    "workspace": ws["id"],
                    "tool": tid,
                    "skill": dup["norm"],
                    "fix_action": {"type": "fix_naming", "skill": dup["norm"]},
                })

    # Non-kebab naming across workspaces
    non_kebab_by_norm: dict[str, list[dict[str, str]]] = {}
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for sinfo in slot["skills"].values():
                if sinfo["broken"]:
                    continue
                if sinfo["name"] != sinfo["norm"]:
                    non_kebab_by_norm.setdefault(sinfo["norm"], []).append({
                        "workspace": ws["id"],
                        "workspace_label": ws["label"],
                        "tool": tid,
                        "raw_name": sinfo["name"],
                    })

    for norm, items in sorted(non_kebab_by_norm.items()):
        locs_base = ", ".join(f"{x['workspace_label']}:{x['tool']}({x['raw_name']})" for x in items[:5])
        locs_en = locs_base + (f" (+{len(items) - 5} more)" if len(items) > 5 else "")
        locs_zh = locs_base + (f" 等 {len(items)} 处" if len(items) > 5 else "")
        issues.append({
            "id": f"naming:{norm}",
            "severity": "warning",
            "category": "naming",
            "title": f"Non-standard naming: {norm}",
            "detail": f"Underscore/non-kebab folder names found; unify to '{norm}': {locs_en}",
            "title_zh": f"命名不规范: {norm}",
            "detail_zh": f"存在下划线/非标准命名，建议统一为 '{norm}': {locs_zh}",
            "skill": norm,
            "items": items,
            "fix_action": {"type": "fix_naming", "skill": norm},
        })

    # 3. Cross-tool drift inside each workspace
    for ws in workspaces:
        p_slot = ws["tools"].get(primary_tool)
        if not p_slot or p_slot["skill_count"] == 0:
            continue
        p_norms = {s["norm"]: s["md5"] for s in p_slot["skills"].values() if not s["broken"]}
        for tid in enabled_tools:
            if tid == primary_tool:
                continue
            t_slot = ws["tools"][tid]
            t_norms = {s["norm"]: s["md5"] for s in t_slot["skills"].values() if not s["broken"]}
            missing = sorted(n for n in p_norms if n not in t_norms)
            differs = sorted(n for n, m in p_norms.items() if n in t_norms and t_norms[n] != m)
            extra = sorted(n for n in t_norms if n not in p_norms)
            if not missing and not differs:
                continue
            if not t_slot["exists"] and ws["id"] != "global" and tid != "claude":
                continue

            parts_en = []
            parts_zh = []
            if missing:
                parts_en.append(f"{len(missing)} missing")
                parts_zh.append(f"缺失 {len(missing)} 个")
            if differs:
                parts_en.append(f"{len(differs)} differing")
                parts_zh.append(f"内容不同 {len(differs)} 个")
            if extra:
                parts_en.append(f"{len(extra)} extra")
                parts_zh.append(f"多出 {len(extra)} 个")
            sample = ", ".join((missing + differs)[:4])
            issues.append({
                "id": f"cross_tool:{ws['id']}:{primary_tool}->{tid}",
                "severity": "warning" if differs else "info",
                "category": "cross_tool_drift",
                "title": f"Cross-tool drift: {ws['label']} ({primary_tool} → {tid})",
                "detail": ", ".join(parts_en) + (f" (e.g. {sample})" if sample else ""),
                "title_zh": f"跨工具未同步: {ws['label']} ({primary_tool} → {tid})",
                "detail_zh": "，".join(parts_zh) + (f"（示例: {sample}）" if sample else ""),
                "workspace": ws["id"],
                "source_tool": primary_tool,
                "target_tool": tid,
                "missing": missing,
                "differs": differs,
                "extra": extra,
                "fix_action": {
                    "type": "sync_tools",
                    "workspaces": [ws["id"]],
                    "source_tool": primary_tool,
                    "target_tools": [tid],
                    "mode": "copy",
                },
            })

    # 4. Worktree drift vs Main Repo
    for rg in scan["repo_groups"]:
        if rg["worktree_count"] == 0:
            continue
        main_ws = ws_map.get(rg["main_id"])
        if not main_ws:
            continue
        m_slot = main_ws["tools"].get(primary_tool)
        m_skills = {s["norm"]: s for s in m_slot["skills"].values() if not s["broken"]} if m_slot else {}

        for wt_id in rg["worktree_ids"]:
            wt_ws = ws_map.get(wt_id)
            if not wt_ws:
                continue
            w_slot = wt_ws["tools"].get(primary_tool)
            w_skills = {s["norm"]: s for s in w_slot["skills"].values() if not s["broken"]} if w_slot else {}

            missing_in_wt = sorted(n for n in m_skills if n not in w_skills)
            only_in_wt = sorted(n for n in w_skills if n not in m_skills)
            differs_wt_newer = []
            differs_main_newer = []
            for n in sorted(set(m_skills) & set(w_skills)):
                if m_skills[n]["md5"] != w_skills[n]["md5"]:
                    if w_skills[n]["mtime"] > m_skills[n]["mtime"] + 2:
                        differs_wt_newer.append(n)
                    else:
                        differs_main_newer.append(n)

            if not (missing_in_wt or only_in_wt or differs_wt_newer or differs_main_newer):
                continue

            parts_en = []
            parts_zh = []
            if missing_in_wt:
                parts_en.append(f"{len(missing_in_wt)} missing from main")
                parts_zh.append(f"缺少主仓 {len(missing_in_wt)} 个")
            if differs_main_newer:
                parts_en.append(f"{len(differs_main_newer)} behind main")
                parts_zh.append(f"落后主仓 {len(differs_main_newer)} 个")
            if differs_wt_newer:
                parts_en.append(f"{len(differs_wt_newer)} newer than main")
                parts_zh.append(f"比主仓更新 {len(differs_wt_newer)} 个")
            if only_in_wt:
                parts_en.append(f"{len(only_in_wt)} worktree-only")
                parts_zh.append(f"仅在 worktree 有 {len(only_in_wt)} 个")

            recommended_src = wt_id if (differs_wt_newer and not differs_main_newer and not missing_in_wt) else rg["main_id"]
            issues.append({
                "id": f"wt_drift:{rg['name']}:{wt_id}",
                "severity": "warning" if not differs_wt_newer else "info",
                "category": "worktree_drift",
                "title": f"Worktree drift: {wt_ws['label']} ↔ {main_ws['label']}",
                "detail": ", ".join(parts_en),
                "title_zh": f"Worktree 漂移: {wt_ws['label']} ↔ {main_ws['label']}",
                "detail_zh": "，".join(parts_zh),
                "repo_group": rg["name"],
                "workspace": wt_id,
                "main_id": rg["main_id"],
                "missing_in_wt": missing_in_wt,
                "only_in_wt": only_in_wt,
                "differs_wt_newer": differs_wt_newer,
                "differs_main_newer": differs_main_newer,
                "fix_action": {
                    "type": "sync_worktrees",
                    "repo_group": rg["name"],
                    "source_workspace": recommended_src,
                    "target_workspaces": [rg["main_id"] if recommended_src == wt_id else wt_id],
                    "tools": [primary_tool],
                    "mode": "copy",
                },
            })

    # 5. Global shadowing (identical redundant copies AND divergent local copies newer/older than Global)
    global_ws = ws_map.get("global")
    if global_ws:
        g_primary = global_ws["tools"].get(primary_tool)
        g_norms = {s["norm"]: s for s in g_primary["skills"].values() if not s["broken"]} if g_primary else {}
        for norm, g_info in sorted(g_norms.items()):
            redundant_locs = []
            newer_locs = []
            older_locs = []
            for ws in workspaces:
                if ws["id"] == "global":
                    continue
                slot = ws["tools"].get(primary_tool)
                if not slot:
                    continue
                for sinfo in slot["skills"].values():
                    if sinfo["norm"] != norm or sinfo["broken"]:
                        continue
                    loc_ref = {"workspace": ws["id"], "workspace_label": ws["label"], "tool": primary_tool}
                    if sinfo["md5"] == g_info["md5"]:
                        redundant_locs.append(loc_ref)
                    elif sinfo["mtime"] > g_info["mtime"] + 2:
                        newer_locs.append(loc_ref)
                    else:
                        older_locs.append(loc_ref)

            if newer_locs:
                ws_list_str = ", ".join(x["workspace_label"] for x in newer_locs)
                issues.append({
                    "id": f"global_newer:{norm}",
                    "severity": "warning",
                    "category": "global_shadow",
                    "title": f"Local copy newer than Global: {norm}",
                    "detail": f"Edited in repo/worktree after Global ({primary_tool}); review and pull back to Global: {ws_list_str}",
                    "title_zh": f"本地副本比 Global 更新: {norm}",
                    "detail_zh": f"在项目/Worktree 中改动过且新于 Global ({primary_tool})，建议检查并回拉到 Global: {ws_list_str}",
                    "skill": norm,
                    "locations": newer_locs,
                    "fix_action": {"type": "open_global_audit", "skill": norm},
                })
            if older_locs:
                ws_list_str = ", ".join(x["workspace_label"] for x in older_locs)
                issues.append({
                    "id": f"global_older:{norm}",
                    "severity": "warning",
                    "category": "global_shadow",
                    "title": f"Stale local copy shadowing Global: {norm}",
                    "detail": f"Older local copy in ({primary_tool}) overrides newer Global skill: {ws_list_str}",
                    "title_zh": f"旧版局部副本覆盖了 Global: {norm}",
                    "detail_zh": f"项目/Worktree 中保留了更旧的局部副本 ({primary_tool})，会覆盖新版 Global: {ws_list_str}",
                    "skill": norm,
                    "locations": older_locs,
                    "fix_action": {
                        "type": "delete_skill",
                        "skill": norm,
                        "targets": [{"workspace": x["workspace"], "tool": x["tool"]} for x in older_locs],
                    },
                })
            if redundant_locs:
                ws_list_str = ", ".join(x["workspace_label"] for x in redundant_locs)
                issues.append({
                    "id": f"global_shadow:{norm}",
                    "severity": "info",
                    "category": "global_shadow",
                    "title": f"Redundant Global duplicate: {norm}",
                    "detail": f"Identical to Global ({primary_tool}); safe to remove project copy in: {ws_list_str}",
                    "title_zh": f"重复的 Global 副本: {norm}",
                    "detail_zh": f"与 Global ({primary_tool}) 内容完全一致的项目副本（可安全清理）: {ws_list_str}",
                    "skill": norm,
                    "locations": redundant_locs,
                    "fix_action": {
                        "type": "delete_skill",
                        "skill": norm,
                        "targets": [{"workspace": x["workspace"], "tool": x["tool"]} for x in redundant_locs],
                    },
                })

    # 6. Git-tracked symlink warning
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            if slot["git"]["mode"] == "tracked" and slot["symlink_count"] > 0:
                issues.append({
                    "id": f"git_symlink:{ws['id']}:{tid}",
                    "severity": "warning",
                    "category": "git_safety",
                    "title": f"Symlinks in git-tracked folder: {ws['label']} ({tid})",
                    "detail": f"{slot['path']} is tracked in Git ({slot['git']['tracked_files']} files) and contains {slot['symlink_count']} symlink(s); Copy mode is recommended.",
                    "title_zh": f"Git 跟踪目录含软链: {ws['label']} ({tid})",
                    "detail_zh": f"{slot['path']} 已被 Git 跟踪 ({slot['git']['tracked_files']} 文件) 且包含 {slot['symlink_count']} 个软链，建议改用 Copy 模式。",
                    "workspace": ws["id"],
                    "tool": tid,
                })

    by_cat: dict[str, int] = {}
    by_sev: dict[str, int] = {"error": 0, "warning": 0, "info": 0}
    for iss in issues:
        by_cat[iss["category"]] = by_cat.get(iss["category"], 0) + 1
        by_sev[iss["severity"]] = by_sev.get(iss["severity"], 0) + 1

    return {
        "total": len(issues),
        "by_severity": by_sev,
        "by_category": by_cat,
        "issues": issues,
    }
