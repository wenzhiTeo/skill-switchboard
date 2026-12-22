"""Workspace, Git worktree, multi-tool, and skill scanner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConfigStore

SKIP_NAMES = {".DS_Store", "__pycache__", ".git", ".venv", "node_modules"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def is_skipped_name(name: str) -> bool:
    """True for caches and OS litter that are not part of a skill.

    Other dotfiles (.env, .gitignore, .mcp.json, ...) ARE part of it. The content fingerprint and every
    copy use this same rule, so copies that compare equal really are interchangeable.
    """
    return name in SKIP_NAMES or name.startswith("._") or Path(name).suffix in SKIP_SUFFIXES


MAX_DIFF_FILE_BYTES = 512 * 1024  # 512 KB cap for text diff preview


def norm_skill_name(name: str) -> str:
    """Normalize skill directory name: api_create -> api-create."""
    cleaned = re.sub(r"[_\s]+", "-", name.strip().lower())
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned or name.lower()


def _extract_description(content: str) -> str:
    """Extract concise description from YAML frontmatter or first markdown line."""
    lines = content.splitlines()
    if lines and lines[0].strip() == "---":
        in_desc = False
        desc_parts: list[str] = []
        for line in lines[1:40]:
            stripped = line.strip()
            if stripped == "---":
                break
            if stripped.startswith("description:"):
                val = stripped[len("description:"):].strip().strip("\"'")
                if val in ("|", ">", "|-", ">-"):
                    in_desc = True
                    continue
                if val:
                    return val[:160]
                in_desc = True
                continue
            if in_desc:
                if line.startswith((" ", "\t")):
                    desc_parts.append(stripped)
                    if len(" ".join(desc_parts)) >= 140:
                        break
                else:
                    break
        if desc_parts:
            return " ".join(desc_parts)[:160]

    for line in lines[:20]:
        s = line.strip()
        if not s or s == "---":
            continue
        if s.startswith("#"):
            return s.lstrip("#").strip()[:160]
        return s[:160]
    return ""


def _collect_skill_files(skill_dir: Path, include_content: bool = False) -> tuple[list[dict[str, Any]], float, int]:
    """Recursively collect files in a skill directory.

    Returns (files_meta, max_mtime, total_bytes).
    Follows symlinked skill_dir transparently via resolved path.
    """
    real_dir = skill_dir.resolve()
    files: list[dict[str, Any]] = []
    max_mtime = 0.0
    total_bytes = 0

    for root, dirs, filenames in os.walk(real_dir):
        dirs[:] = sorted(d for d in dirs if not is_skipped_name(d))
        for fname in sorted(filenames):
            if is_skipped_name(fname):
                continue
            p = Path(root) / fname
            try:
                st = p.stat()
            except OSError:
                continue
            rel = p.relative_to(real_dir).as_posix()
            max_mtime = max(max_mtime, st.st_mtime)
            total_bytes += st.st_size
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            md5 = hashlib.md5(raw).hexdigest()[:8]
            entry: dict[str, Any] = {
                "rel": rel,
                "md5": md5,
                "size": st.st_size,
                "mtime": st.st_mtime,
            }
            if include_content:
                if st.st_size > MAX_DIFF_FILE_BYTES:
                    entry["content"] = f"[File too large to preview: {st.st_size:,} bytes]"
                    entry["binary"] = True
                elif b"\x00" in raw[:4096]:
                    entry["content"] = f"[Binary file: {st.st_size:,} bytes, md5:{md5}]"
                    entry["binary"] = True
                else:
                    try:
                        entry["content"] = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        try:
                            entry["content"] = raw.decode("gbk")
                        except UnicodeDecodeError:
                            entry["content"] = raw.decode("utf-8", errors="replace")
                    entry["binary"] = False
            files.append(entry)

    files.sort(key=lambda x: x["rel"])
    return files, max_mtime, total_bytes


def read_skill_entry(entry_path: Path, include_content: bool = False) -> dict[str, Any] | None:
    """Inspect a single candidate directory/symlink inside a tool's skills folder.

    Returns skill metadata dict, or a broken-symlink marker dict if entry is a
    dangling symlink, or None if not a skill (e.g. README.md / .zip / empty non-skill dir).
    """
    is_symlink = entry_path.is_symlink()
    symlink_target = os.readlink(entry_path) if is_symlink else None

    if is_symlink and not entry_path.exists():
        return {
            "name": entry_path.name,
            "norm": norm_skill_name(entry_path.name),
            "path": str(entry_path),
            "resolved_path": str((entry_path.parent / symlink_target).resolve()) if symlink_target else None,
            "is_symlink": True,
            "symlink_target": symlink_target,
            "broken": True,
            "md5": "broken",
            "mtime": 0.0,
            "mtime_iso": "",
            "lines": 0,
            "files_count": 0,
            "total_bytes": 0,
            "description": f"Broken symlink -> {symlink_target}",
            "files": [],
        }

    if not entry_path.is_dir():
        return None

    main_file: Path | None = None
    for fname in ("SKILL.md", "skill.md"):
        candidate = entry_path / fname
        if candidate.is_file():
            main_file = candidate
            break
    if main_file is None:
        return None

    try:
        main_content = main_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    files, max_mtime, total_bytes = _collect_skill_files(entry_path, include_content=include_content)

    h = hashlib.md5()
    for f in files:
        h.update(f["rel"].encode("utf-8"))
        h.update(b"\0")
        h.update(f["md5"].encode("ascii"))
        h.update(b"\0")
    composite_md5 = h.hexdigest()[:8]

    resolved = str(entry_path.resolve())
    mtime_iso = datetime.fromtimestamp(max_mtime).strftime("%Y-%m-%d %H:%M") if max_mtime > 0 else ""

    return {
        "name": entry_path.name,
        "norm": norm_skill_name(entry_path.name),
        "path": str(entry_path),
        "resolved_path": resolved,
        "main_file": str(main_file),
        "is_symlink": is_symlink,
        "symlink_target": symlink_target,
        "via_manifest": False,
        "manifest_file": None,
        "manifest_source_dir": None,
        "broken": False,
        "md5": composite_md5,
        "mtime": max_mtime,
        "mtime_iso": mtime_iso,
        "lines": main_content.count("\n") + 1,
        "files_count": len(files),
        "total_bytes": total_bytes,
        "description": _extract_description(main_content),
        "files": files,
    }


def _matches_manifest_pattern(name: str, pattern: str) -> bool:
    """Match an entry name against a skills.json include_only / exclude pattern."""
    if name == pattern or norm_skill_name(name) == norm_skill_name(pattern):
        return True
    try:
        return bool(re.fullmatch(pattern, name))
    except re.error:
        return False


def _scan_manifest_skills(
    manifest_path: Path,
    workspace_root: Path | None,
    include_content: bool = False,
    _visited: set[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Read Antigravity `skills.json` (`entries` + `inherits`, honoring `include_only` & `exclude`).

    Returns (mounted_skills_by_name, raw_entries_summary).
    """
    visited = _visited if _visited is not None else set()
    real_mf = str(manifest_path.resolve()) if manifest_path.exists() else str(manifest_path)
    if real_mf in visited or not manifest_path.is_file():
        return {}, []
    visited.add(real_mf)

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []
    if not isinstance(data, dict):
        return {}, []

    mounted: dict[str, dict[str, Any]] = {}
    entries_meta: list[dict[str, Any]] = []

    def _resolve_entry_path(raw_p: str) -> Path:
        if raw_p.startswith("~/"):
            return Path(raw_p).expanduser()
        if raw_p.startswith("/"):
            return Path(raw_p)
        # Relative path: check relative to manifest dir first, fallback to workspace_root
        cand = manifest_path.parent / raw_p
        if cand.exists() or workspace_root is None:
            return cand
        return workspace_root / raw_p

    # 1. Process inherited manifests first
    for inh in data.get("inherits", []):
        if not isinstance(inh, dict) or not inh.get("path"):
            continue
        inh_path = _resolve_entry_path(str(inh["path"]))
        inh_skills, _ = _scan_manifest_skills(inh_path, workspace_root, include_content, visited)
        inc = inh.get("include_only")
        exc = inh.get("exclude") or []
        for sname, sinfo in inh_skills.items():
            if inc is not None and not any(_matches_manifest_pattern(sname, pat) for pat in inc):
                continue
            if any(_matches_manifest_pattern(sname, pat) for pat in exc):
                continue
            mounted[sname] = sinfo

    # 2. Process direct entries
    for ent in data.get("entries", []):
        if not isinstance(ent, dict) or not ent.get("path"):
            continue
        raw_p = str(ent["path"])
        target_dir = _resolve_entry_path(raw_p)
        inc = ent.get("include_only")
        exc = ent.get("exclude") or []
        loaded_names: list[str] = []

        if target_dir.is_dir():
            for child in sorted(target_dir.iterdir(), key=lambda p: p.name.lower()):
                if child.name.startswith("."):
                    continue
                if inc is not None and not any(_matches_manifest_pattern(child.name, pat) for pat in inc):
                    continue
                if any(_matches_manifest_pattern(child.name, pat) for pat in exc):
                    continue
                info = read_skill_entry(child, include_content=include_content)
                if not info or info["broken"]:
                    continue
                info_copy = dict(info)
                info_copy["via_manifest"] = True
                info_copy["manifest_file"] = str(manifest_path)
                info_copy["manifest_source_dir"] = str(target_dir)
                mounted[info_copy["name"]] = info_copy
                loaded_names.append(info_copy["name"])

        entries_meta.append({
            "path": raw_p,
            "resolved_path": str(target_dir),
            "exists": target_dir.is_dir(),
            "include_only": inc,
            "exclude": exc,
            "loaded_skills": loaded_names,
        })

    return mounted, entries_meta


def _run_git(cwd: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return res.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _parse_worktree_list(repo_dir: Path) -> list[dict[str, Any]]:
    """Use `git worktree list --porcelain` to discover main repo + ALL worktrees."""
    out = _run_git(repo_dir, "worktree", "list", "--porcelain")
    if not out:
        return []
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in out.splitlines():
        if not line.strip():
            if current.get("path"):
                entries.append(current)
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = Path(line[len("worktree "):].strip())
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            current["branch"] = "(detached)"
        elif line == "bare":
            current["bare"] = True
        elif line == "prunable":
            current["prunable"] = True
    if current.get("path"):
        entries.append(current)
    return entries


def _git_status_for_dir(workspace_root: Path, rel_tool_dir: str, is_git: bool) -> dict[str, Any]:
    """Determine if a tool's parent folder (e.g. `.codebuddy`) is tracked, ignored, or untracked."""
    if not is_git:
        return {"mode": "non-git", "tracked_files": 0}

    top_dir = Path(rel_tool_dir).parts[0] if Path(rel_tool_dir).parts else rel_tool_dir
    tracked_out = _run_git(workspace_root, "ls-files", top_dir)
    tracked_count = len([ln for ln in (tracked_out or "").splitlines() if ln.strip()])
    if tracked_count > 0:
        return {"mode": "tracked", "tracked_files": tracked_count}

    ignore_res = _run_git(workspace_root, "check-ignore", "-q", top_dir)
    # _run_git returns "" (truthy check -> is not None) on exit code 0 (ignored)
    if ignore_res is not None:
        return {"mode": "ignored", "tracked_files": 0}
    return {"mode": "untracked", "tracked_files": 0}


def _scan_tool_slot(
    skills_dir: Path,
    workspace_root: Path | None,
    rel_tool_dir: str | None,
    is_git: bool,
    include_content: bool = False,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Scan a single (workspace, tool) skills directory + optional skills.json manifest."""
    is_dir_symlink = skills_dir.is_symlink()
    dir_symlink_target = os.readlink(skills_dir) if is_dir_symlink else None
    dir_exists = skills_dir.exists()
    manifest_exists = bool(manifest_path and manifest_path.is_file())
    exists = dir_exists or manifest_exists

    skills: dict[str, dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    ghost_dirs: list[dict[str, Any]] = []
    broken_count = 0
    symlink_count = 0
    manifest_count = 0
    manifest_entries: list[dict[str, Any]] = []

    seen_norms: dict[str, list[str]] = {}

    # 1. Load skills declared via skills.json first (direct folder entries override manifest on conflict)
    if manifest_path and manifest_exists:
        mounted, manifest_entries = _scan_manifest_skills(
            manifest_path, workspace_root=workspace_root, include_content=include_content
        )
        for mname, minfo in mounted.items():
            skills[mname] = minfo
            manifest_count += 1

    # 2. Scan direct skills_dir
    if dir_exists and skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            info = read_skill_entry(entry, include_content=include_content)
            if not info:
                if entry.is_dir() and not entry.is_symlink() and entry.name not in SKIP_NAMES:
                    children = [c.name for c in sorted(entry.iterdir()) if not c.name.startswith(".")]
                    ghost_dirs.append({"name": entry.name, "path": str(entry), "children": children[:8]})
                continue
            # If direct folder overrides a manifest-mounted skill of same norm, replace manifest entry
            prior_mf_keys = [
                k for k, v in skills.items()
                if v.get("via_manifest") and v["norm"] == info["norm"]
            ]
            for pk in prior_mf_keys:
                del skills[pk]
                manifest_count -= 1

            skills[info["name"]] = info
            if info["broken"]:
                broken_count += 1
            if info["is_symlink"]:
                symlink_count += 1
            seen_norms.setdefault(info["norm"], []).append(info["name"])

        for norm, raw_names in seen_norms.items():
            if len(raw_names) > 1:
                duplicates.append({"norm": norm, "names": raw_names})

    git_info = (
        _git_status_for_dir(workspace_root, rel_tool_dir, is_git)
        if workspace_root and rel_tool_dir
        else {"mode": "global", "tracked_files": 0}
    )

    return {
        "path": str(skills_dir),
        "manifest_path": str(manifest_path) if manifest_path else None,
        "manifest_exists": manifest_exists,
        "manifest_entries": manifest_entries,
        "manifest_count": manifest_count,
        "exists": exists,
        "dir_exists": dir_exists,
        "is_dir_symlink": is_dir_symlink,
        "dir_symlink_target": dir_symlink_target,
        "git": git_info,
        "skill_count": len(skills),
        "symlink_count": symlink_count,
        "broken_count": broken_count,
        "same_dir_duplicates": duplicates,
        "ghost_dirs": ghost_dirs,
        "skills": skills,
    }


def _resolve_link_source_label(
    resolved_path: str,
    resolved_index: dict[str, list[tuple[str, str, str]]],
    self_ws: str,
    self_tool: str,
) -> dict[str, str] | None:
    """Find which other (workspace, tool, raw_name) a symlink resolves to."""
    matches = resolved_index.get(resolved_path, [])
    for ws_id, tool_id, raw_name in matches:
        if ws_id == self_ws and tool_id == self_tool:
            continue
        return {"workspace": ws_id, "tool": tool_id, "name": raw_name}
    return None


def _make_workspace_id(path: Path, seen_ids: set[str], preferred: str | None = None, repo_name: str | None = None) -> str:
    base = preferred or path.name
    if repo_name and base != repo_name and path.parent.name.endswith(".worktrees"):
        base = f"{repo_name}/{path.name}"
    candidate = base
    i = 2
    while candidate in seen_ids:
        candidate = f"{base}-{i}"
        i += 1
    seen_ids.add(candidate)
    return candidate


# Folders never worth descending into while looking for repositories.
_SCAN_SKIP_DIRS = {"node_modules", "vendor", "__pycache__", "venv", "site-packages"}


def _walk_scan_root(root: Path, max_depth: int) -> list[tuple[int, Path]]:
    """Directories under `root` up to `max_depth` levels deep, breadth-first, as (depth, path).

    Does not descend into git checkouts (a repo's own subfolders are not separate workspaces),
    `*.worktrees` folders (their worktrees are found through `git worktree list`), dot folders
    or symlinked folders.
    """
    found: list[tuple[int, Path]] = []
    frontier = [root]
    for depth in range(1, max(1, max_depth) + 1):
        next_frontier: list[Path] = []
        for parent in frontier:
            try:
                children = sorted(
                    (c for c in parent.iterdir() if c.is_dir() and not c.name.startswith(".")),
                    key=lambda c: c.name.lower(),
                )
            except OSError:
                continue
            for child in children:
                if child.name in _SCAN_SKIP_DIRS or child.name.endswith(".worktrees"):
                    continue
                found.append((depth, child))
                if not child.is_symlink() and not (child / ".git").exists():
                    next_frontier.append(child)
        frontier = next_frontier
    return found


def _has_any_agent_dir(root: Path, tools: dict[str, dict[str, Any]]) -> bool:
    for t in tools.values():
        pdir = t.get("project_dir")
        if not pdir:
            continue
        if (root / pdir).exists() or (root / pdir).is_symlink():
            return True
        top = Path(pdir).parts[0]
        if (root / top).exists():
            return True
    return False


def scan_all(store: ConfigStore, include_content: bool = False) -> dict[str, Any]:
    """Full multi-repo, multi-worktree, multi-tool scan."""
    cfg = store.load()
    all_tools: dict[str, dict[str, Any]] = cfg["tools"]
    enabled_tools = [t for t in all_tools.values() if t.get("enabled", True)]
    enabled_tool_ids = [t["id"] for t in enabled_tools]
    primary_tool = cfg.get("primary_tool", "codebuddy")
    if primary_tool not in enabled_tool_ids and enabled_tool_ids:
        primary_tool = enabled_tool_ids[0]

    hidden_set = set(cfg.get("hidden_workspaces", []))
    workspaces: list[dict[str, Any]] = []
    all_discovered_meta: list[dict[str, Any]] = []  # includes hidden for Settings view
    seen_paths: set[str] = set()
    seen_ids: set[str] = {"global"}

    # 1. Global workspace (always first, never hidden)
    global_slots: dict[str, dict[str, Any]] = {}
    for t in enabled_tools:
        gpath = Path(t["global_dir"]).expanduser()
        gmf = Path(t["global_manifest"]).expanduser() if t.get("global_manifest") else None
        global_slots[t["id"]] = _scan_tool_slot(
            gpath, None, None, False, include_content=include_content, manifest_path=gmf
        )

    global_ws = {
        "id": "global",
        "label": "Global (~)",
        "path": str(Path.home()),
        "type": "global",
        "repo_group": None,
        "is_main_repo": False,
        "branch": None,
        "source": "builtin",
        "hidden": False,
        "tools": global_slots,
    }
    workspaces.append(global_ws)

    # 2. Discover repos + worktrees from configured scan_roots
    discovered_raw: list[dict[str, Any]] = []
    # Repo group names double as Hub folder names (`~/.skills/repos/<name>`), so two different
    # repositories must never share one. The first repo seen keeps its folder name; later repos
    # with the same folder name get `-2`, `-3`, ... (scan order is stable: roots in config order,
    # shallower folders first).
    group_names: dict[str, str] = {}  # main repo real path -> unique group name
    used_group_names: set[str] = set()

    def group_name_for(main_repo: Path) -> str:
        try:
            key = str(main_repo.resolve())
        except OSError:
            key = str(main_repo)
        if key not in group_names:
            base = main_repo.name
            name, i = base, 2
            while name in used_group_names:
                name = f"{base}-{i}"
                i += 1
            used_group_names.add(name)
            group_names[key] = name
        return group_names[key]

    scan_depth = int(cfg.get("scan_depth") or 1)
    root_dirs: list[tuple[int, int, Path]] = []  # (depth, root index, path)
    for root_idx, root_str in enumerate(cfg.get("scan_roots", [])):
        root_dir = Path(root_str).expanduser()
        if root_dir.is_dir():
            root_dirs.extend((depth, root_idx, d) for depth, d in _walk_scan_root(root_dir, scan_depth))
    # Shallow folders across all roots first, so repos found before nesting was supported keep their names.
    root_dirs.sort(key=lambda x: (x[0], x[1]))
    candidate_dirs = [d for _, _, d in root_dirs]

    def register_candidate(
        entry_path: Path,
        ws_type: str,
        repo_group: str | None,
        is_main: bool,
        branch: str | None,
        source: str,
        preferred_id: str | None = None,
        label_override: str | None = None,
    ) -> None:
        try:
            real_str = str(entry_path.resolve())
        except OSError:
            return
        if real_str in seen_paths or not entry_path.exists():
            return
        seen_paths.add(real_str)
        ws_id = _make_workspace_id(entry_path, seen_ids, preferred=preferred_id, repo_name=repo_group)
        label = label_override or (
            f"{entry_path.name}" if not (repo_group and entry_path.parent.name.endswith(".worktrees"))
            else f"{repo_group}/{entry_path.name}"
        )
        discovered_raw.append({
            "id": ws_id,
            "label": label,
            "path": str(entry_path),
            "real_path": real_str,
            "type": ws_type,
            "repo_group": repo_group,
            "is_main_repo": is_main,
            "branch": branch,
            "source": source,
            "is_git": ws_type in ("repo", "worktree"),
        })

    # Pass A: Main git repos + all their git-registered worktrees (including nested *.worktrees/*)
    for entry in candidate_dirs:
        git_p = entry / ".git"
        if git_p.is_dir():
            wts = _parse_worktree_list(entry)

            # Check if main repo OR any of its worktrees has any agent dir
            wt_paths = [w["path"] for w in wts if w.get("path") and not w.get("bare")]
            if not wt_paths:
                wt_paths = [entry]
            any_agent = any(_has_any_agent_dir(wp, all_tools) for wp in wt_paths)
            if not any_agent and len(wt_paths) <= 1:
                continue
            repo_name = group_name_for(entry)

            if wts:
                for idx, wt in enumerate(wts):
                    if wt.get("bare") or wt.get("prunable"):
                        continue
                    wpath: Path = wt["path"]
                    if not wpath.exists():
                        continue
                    is_main = wpath.resolve() == entry.resolve() or idx == 0
                    register_candidate(
                        entry_path=wpath,
                        ws_type="repo" if is_main else "worktree",
                        repo_group=repo_name,
                        is_main=is_main,
                        branch=wt.get("branch"),
                        source="auto",
                    )
            else:
                branch = (_run_git(entry, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
                register_candidate(
                    entry_path=entry,
                    ws_type="repo",
                    repo_group=repo_name,
                    is_main=True,
                    branch=branch,
                    source="auto",
                )

    # Pass B: Standalone directories or orphaned worktrees inside scan_roots not yet seen
    for entry in candidate_dirs:
        if str(entry.resolve()) in seen_paths:
            continue
        if _has_any_agent_dir(entry, all_tools):
            is_wt = (entry / ".git").is_file()
            repo_group = None
            branch = None
            if is_wt:
                try:
                    raw_git = (entry / ".git").read_text(encoding="utf-8").strip()
                    if "gitdir:" in raw_git and "/.git/worktrees/" in raw_git:
                        main_git = raw_git.split("gitdir:")[1].strip().split("/.git/worktrees/")[0]
                        repo_group = group_name_for(Path(main_git))
                except OSError:
                    pass
                branch = (_run_git(entry, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
            register_candidate(
                entry_path=entry,
                ws_type="worktree" if is_wt else "project",
                repo_group=repo_group,
                is_main=not is_wt,
                branch=branch,
                source="auto",
            )

    # Pass C: Manually configured custom projects
    for cname, cdata in cfg.get("custom_projects", {}).items():
        if not isinstance(cdata, dict) or not cdata.get("path"):
            continue
        cpath = Path(cdata["path"]).expanduser()
        if not cpath.exists():
            continue
        is_git_repo = (cpath / ".git").is_dir()
        is_git_wt = (cpath / ".git").is_file()
        branch = (_run_git(cpath, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None if (is_git_repo or is_git_wt) else None
        custom_group = group_name_for(cpath) if is_git_repo else None
        register_candidate(
            entry_path=cpath,
            ws_type="repo" if is_git_repo else ("worktree" if is_git_wt else "custom"),
            repo_group=custom_group,
            is_main=not is_git_wt,
            branch=branch,
            source="custom",
            preferred_id=cname,
            label_override=cdata.get("label") or cname,
        )
        # Also discover worktrees of custom git repo
        if is_git_repo:
            for wt in _parse_worktree_list(cpath):
                wpath = wt.get("path")
                if not wpath or wt.get("bare") or wt.get("prunable") or wpath.resolve() == cpath.resolve():
                    continue
                register_candidate(
                    entry_path=wpath,
                    ws_type="worktree",
                    repo_group=custom_group,
                    is_main=False,
                    branch=wt.get("branch"),
                    source="custom-wt",
                )

    # Sort discovered workspaces: grouped by repo_group, main repo before its worktrees
    discovered_raw.sort(
        key=lambda w: (
            (w["repo_group"] or w["id"]).lower(),
            0 if w["is_main_repo"] else 1,
            w["id"].lower(),
        )
    )

    # Scan tool slots for each discovered workspace
    for raw_ws in discovered_raw:
        ws_root = Path(raw_ws["path"])
        is_hidden = raw_ws["id"] in hidden_set or (
            raw_ws["repo_group"] in hidden_set and raw_ws["id"] == raw_ws["repo_group"]
        )
        all_discovered_meta.append({
            "id": raw_ws["id"],
            "label": raw_ws["label"],
            "path": raw_ws["path"],
            "type": raw_ws["type"],
            "repo_group": raw_ws["repo_group"],
            "is_main_repo": raw_ws["is_main_repo"],
            "branch": raw_ws["branch"],
            "source": raw_ws["source"],
            "hidden": is_hidden,
        })
        if is_hidden:
            continue

        tool_slots: dict[str, dict[str, Any]] = {}
        for t in enabled_tools:
            pdir = t["project_dir"]
            skills_dir = ws_root / pdir
            pmf = (ws_root / t["project_manifest"]) if t.get("project_manifest") else None
            tool_slots[t["id"]] = _scan_tool_slot(
                skills_dir,
                workspace_root=ws_root,
                rel_tool_dir=pdir,
                is_git=raw_ws["is_git"],
                include_content=include_content,
                manifest_path=pmf,
            )

        workspaces.append({
            "id": raw_ws["id"],
            "label": raw_ws["label"],
            "path": raw_ws["path"],
            "type": raw_ws["type"],
            "repo_group": raw_ws["repo_group"],
            "is_main_repo": raw_ws["is_main_repo"],
            "branch": raw_ws["branch"],
            "source": raw_ws["source"],
            "hidden": False,
            "tools": tool_slots,
        })

    # Build resolved-path index so we can label symlinks cleanly (e.g. "linked -> codebuddy")
    resolved_index: dict[str, list[tuple[str, str, str]]] = {}
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for raw_name, sinfo in slot["skills"].items():
                if not sinfo["is_symlink"] and not sinfo["broken"]:
                    resolved_index.setdefault(sinfo["resolved_path"], []).append((ws["id"], tid, raw_name))

    # Attach link_source metadata
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for sinfo in slot["skills"].values():
                if sinfo["is_symlink"] and not sinfo["broken"]:
                    sinfo["linked_to"] = _resolve_link_source_label(
                        sinfo["resolved_path"], resolved_index, ws["id"], tid
                    )
                else:
                    sinfo["linked_to"] = None

    # Build Repo Groups summary
    repo_groups: list[dict[str, Any]] = []
    group_members: dict[str, list[dict[str, Any]]] = {}
    standalone_workspaces: list[dict[str, Any]] = []
    for ws in workspaces:
        if ws["type"] == "global":
            continue
        rg = ws.get("repo_group")
        if rg:
            group_members.setdefault(rg, []).append(ws)
        else:
            standalone_workspaces.append(ws)

    for rg_name, members in group_members.items():
        main_ws = next((m for m in members if m["is_main_repo"]), members[0])
        wts = [m for m in members if m["id"] != main_ws["id"]]
        repo_groups.append({
            "name": rg_name,
            "main_id": main_ws["id"],
            "worktree_ids": [w["id"] for w in wts],
            "member_ids": [m["id"] for m in members],
            "worktree_count": len(wts),
        })

    # Build 3D Skill Matrix: norm -> { locations: { ws_id: { tool_id: [skill_info, ...] } } }
    # Note: usually 1 entry per (ws_id, tool_id), but can be >1 when e.g. both `api-create` and `api_create` exist!
    matrix: dict[str, dict[str, Any]] = {}
    for ws in workspaces:
        for tid, slot in ws["tools"].items():
            for raw_name, sinfo in slot["skills"].items():
                n = sinfo["norm"]
                if n not in matrix:
                    matrix[n] = {
                        "norm": n,
                        "canonical": n,
                        "description": "",
                        "locations": {},  # ws_id -> tool_id -> skill_info (primary) + variants
                        "all_instances": [],
                    }
                if sinfo["description"] and not matrix[n]["description"]:
                    matrix[n]["description"] = sinfo["description"]

                ws_bucket = matrix[n]["locations"].setdefault(ws["id"], {})
                # If same dir has both `api-create` and `api_create`, prefer exact kebab match or newest
                if tid in ws_bucket:
                    existing = ws_bucket[tid]
                    existing.setdefault("conflicts", []).append(sinfo)
                    if raw_name == n and existing["name"] != n:
                        old = {k: v for k, v in existing.items() if k != "conflicts"}
                        sinfo_copy = dict(sinfo)
                        sinfo_copy["conflicts"] = [old] + [c for c in existing.get("conflicts", []) if c is not sinfo]
                        ws_bucket[tid] = sinfo_copy
                else:
                    ws_bucket[tid] = dict(sinfo)

                matrix[n]["all_instances"].append({
                    "workspace": ws["id"],
                    "tool": tid,
                    "name": raw_name,
                    "md5": sinfo["md5"],
                    "mtime": sinfo["mtime"],
                    "mtime_iso": sinfo["mtime_iso"],
                    "is_symlink": sinfo["is_symlink"],
                    "broken": sinfo["broken"],
                    "linked_to": sinfo.get("linked_to"),
                })

    # Compute per-skill statuses: synced, differs, single, cross_tool_drift, worktree_drift, newest_slot
    skills_list: list[dict[str, Any]] = []
    cross_tool_drift_skills = 0
    worktree_drift_skills = 0

    for norm_name in sorted(matrix.keys()):
        entry = matrix[norm_name]
        instances = [i for i in entry["all_instances"] if not i["broken"]]
        valid_md5s = {i["md5"] for i in instances}
        has_broken = any(i["broken"] for i in entry["all_instances"])

        if has_broken and not instances:
            status = "broken"
        elif len(instances) <= 1:
            status = "single"
        elif len(valid_md5s) == 1:
            status = "synced"
        else:
            status = "differs"

        # Find newest instance(s)
        max_mtime = max((i["mtime"] for i in instances), default=0.0)
        newest_slots = [
            f"{i['workspace']}:{i['tool']}"
            for i in instances
            if max_mtime > 0 and abs(i["mtime"] - max_mtime) < 1.0
        ]

        # Detect cross-tool drift (within same workspace, enabled tools disagree or missing vs primary)
        cross_tool_drift = False
        for ws_id, tool_map in entry["locations"].items():
            tool_md5s = {info["md5"] for info in tool_map.values() if not info["broken"]}
            if len(tool_md5s) > 1:
                cross_tool_drift = True
                break
            # Primary tool has it, another enabled tool in same workspace that already exists lacks it
            ws_obj = next((w for w in workspaces if w["id"] == ws_id), None)
            if ws_obj and primary_tool in tool_map:
                for tid in enabled_tool_ids:
                    if tid == primary_tool:
                        continue
                    if ws_obj["tools"][tid]["exists"] and tid not in tool_map:
                        cross_tool_drift = True
                        break
            if cross_tool_drift:
                break

        # Detect worktree drift (members of same repo_group disagree on primary tool)
        worktree_drift = False
        for rg in repo_groups:
            if len(rg["member_ids"]) < 2:
                continue
            member_md5s: set[str | None] = set()
            any_present = False
            for mid in rg["member_ids"]:
                tmap = entry["locations"].get(mid, {})
                if primary_tool in tmap and not tmap[primary_tool]["broken"]:
                    member_md5s.add(tmap[primary_tool]["md5"])
                    any_present = True
                else:
                    member_md5s.add(None)
            if any_present and len(member_md5s) > 1:
                worktree_drift = True
                break

        if cross_tool_drift:
            cross_tool_drift_skills += 1
        if worktree_drift:
            worktree_drift_skills += 1

        # Trim heavy fields in default matrix output when include_content is False
        compact_locs: dict[str, dict[str, Any]] = {}
        for ws_id, tmap in entry["locations"].items():
            compact_locs[ws_id] = {}
            for tid, info in tmap.items():
                item = {
                    "name": info["name"],
                    "path": info["path"],
                    "md5": info["md5"],
                    "mtime": info["mtime"],
                    "mtime_iso": info["mtime_iso"],
                    "lines": info["lines"],
                    "files_count": info["files_count"],
                    "total_bytes": info["total_bytes"],
                    "is_symlink": info["is_symlink"],
                    "symlink_target": info["symlink_target"],
                    "via_manifest": bool(info.get("via_manifest")),
                    "manifest_file": info.get("manifest_file"),
                    "manifest_source_dir": info.get("manifest_source_dir"),
                    "broken": info["broken"],
                    "linked_to": info.get("linked_to"),
                    "has_same_dir_conflict": bool(info.get("conflicts")),
                    "conflict_names": [c["name"] for c in info.get("conflicts", [])],
                }
                if include_content:
                    item["files"] = info.get("files", [])
                compact_locs[ws_id][tid] = item

        skills_list.append({
            "norm": norm_name,
            "canonical": norm_name,
            "description": entry["description"],
            "category": cfg.get("categories", {}).get(norm_name, "auto"),
            "status": status,
            "has_broken": has_broken,
            "cross_tool_drift": cross_tool_drift,
            "worktree_drift": worktree_drift,
            "newest_slots": newest_slots,
            "max_mtime": max_mtime,
            "max_mtime_iso": datetime.fromtimestamp(max_mtime).strftime("%Y-%m-%d %H:%M") if max_mtime > 0 else "",
            "workspace_count": len(entry["locations"]),
            "copy_count": len(entry["all_instances"]),
            "locations": compact_locs,
        })

    # Compute per-workspace summary metrics (drift vs primary tool, drift vs main repo)
    ws_by_id = {w["id"]: w for w in workspaces}
    for ws in workspaces:
        p_slot = ws["tools"].get(primary_tool)
        p_norms = {s["norm"]: s["md5"] for s in p_slot["skills"].values() if not s["broken"]} if p_slot else {}

        tool_drift_summary: dict[str, dict[str, int]] = {}
        for tid, slot in ws["tools"].items():
            if tid == primary_tool:
                continue
            t_norms = {s["norm"]: s["md5"] for s in slot["skills"].values() if not s["broken"]}
            missing = sum(1 for n in p_norms if n not in t_norms)
            differs = sum(1 for n, m in p_norms.items() if n in t_norms and t_norms[n] != m)
            extra = sum(1 for n in t_norms if n not in p_norms)
            tool_drift_summary[tid] = {"missing": missing, "differs": differs, "extra": extra}
        ws["cross_tool_drift"] = tool_drift_summary

        # Worktree drift vs main repo (on primary tool)
        ws["main_drift"] = None
        if ws["type"] == "worktree" and ws.get("repo_group"):
            rg = next((g for g in repo_groups if g["name"] == ws["repo_group"]), None)
            if rg and rg["main_id"] in ws_by_id:
                main_ws = ws_by_id[rg["main_id"]]
                m_slot = main_ws["tools"].get(primary_tool)
                m_norms = {s["norm"]: s["md5"] for s in m_slot["skills"].values() if not s["broken"]} if m_slot else {}
                missing_from_wt = sum(1 for n in m_norms if n not in p_norms)
                only_in_wt = sum(1 for n in p_norms if n not in m_norms)
                differs_from_main = sum(1 for n, m in m_norms.items() if n in p_norms and p_norms[n] != m)
                ws["main_drift"] = {
                    "main_id": main_ws["id"],
                    "missing": missing_from_wt,
                    "extra": only_in_wt,
                    "differs": differs_from_main,
                    "in_sync": (missing_from_wt == 0 and only_in_wt == 0 and differs_from_main == 0),
                }

    # Build compact workspace representation (without full file blobs)
    workspaces_out = []
    for ws in workspaces:
        tools_compact = {}
        for tid, slot in ws["tools"].items():
            tools_compact[tid] = {
                "path": slot["path"],
                "manifest_path": slot.get("manifest_path"),
                "manifest_exists": slot.get("manifest_exists", False),
                "manifest_count": slot.get("manifest_count", 0),
                "exists": slot["exists"],
                "is_dir_symlink": slot["is_dir_symlink"],
                "dir_symlink_target": slot["dir_symlink_target"],
                "git": slot["git"],
                "skill_count": slot["skill_count"],
                "symlink_count": slot["symlink_count"],
                "broken_count": slot["broken_count"],
                "same_dir_duplicates": slot["same_dir_duplicates"],
                "ghost_dirs": slot["ghost_dirs"],
                "skill_names": sorted(slot["skills"].keys()),
            }
        workspaces_out.append({
            "id": ws["id"],
            "label": ws["label"],
            "path": ws["path"],
            "type": ws["type"],
            "repo_group": ws["repo_group"],
            "is_main_repo": ws["is_main_repo"],
            "branch": ws["branch"],
            "source": ws["source"],
            "tools": tools_compact,
            "cross_tool_drift": ws["cross_tool_drift"],
            "main_drift": ws["main_drift"],
        })

    return {
        "primary_tool": primary_tool,
        "tools": enabled_tools,
        "all_tools": list(all_tools.values()),
        "workspaces": workspaces_out,
        "all_discovered_workspaces": all_discovered_meta,
        "repo_groups": repo_groups,
        "standalone_ids": [w["id"] for w in standalone_workspaces],
        "skills": skills_list,
        "summary": {
            "total_workspaces": len(workspaces_out),
            "total_repos": len(repo_groups) + len(standalone_workspaces),
            "total_worktrees": sum(1 for w in workspaces_out if w["type"] == "worktree"),
            "enabled_tools": len(enabled_tools),
            "total_skills": len(skills_list),
            "synced": sum(1 for s in skills_list if s["status"] == "synced"),
            "differs": sum(1 for s in skills_list if s["status"] == "differs"),
            "single": sum(1 for s in skills_list if s["status"] == "single"),
            "cross_tool_drift": cross_tool_drift_skills,
            "worktree_drift": worktree_drift_skills,
        },
        # Keep raw workspaces attached internally for callers needing full paths/skills (stripped in JSON API)
        "_raw_workspaces": workspaces,
    }


def get_skill_diff_payload(store: ConfigStore, skill_norm: str) -> dict[str, Any]:
    """Load full file contents for every (workspace, tool) copy of a skill (plus Central Hub if present)."""
    scan = scan_all(store, include_content=True)
    skill = next((s for s in scan["skills"] if s["norm"] == skill_norm), None)

    ws_labels = {w["id"]: w["label"] for w in scan["workspaces"]}
    tool_labels = {t["id"]: t["label"] for t in scan["tools"]}

    slots: list[dict[str, Any]] = []
    contents: dict[str, dict[str, str]] = {}

    if skill:
        for ws_id, tmap in skill["locations"].items():
            for tid, info in tmap.items():
                if info["broken"]:
                    continue
                slot_key = f"{ws_id}:{tid}"
                slots.append({
                    "key": slot_key,
                    "workspace": ws_id,
                    "workspace_label": ws_labels.get(ws_id, ws_id),
                    "tool": tid,
                    "tool_label": tool_labels.get(tid, tid),
                    "name": info["name"],
                    "path": info["path"],
                    "md5": info["md5"],
                    "mtime": info["mtime"],
                    "mtime_iso": info["mtime_iso"],
                    "is_symlink": info["is_symlink"],
                    "symlink_target": info["symlink_target"],
                    "linked_to": info.get("linked_to"),
                    "is_newest": slot_key in skill["newest_slots"],
                })
                contents[slot_key] = {f["rel"]: f.get("content", "") for f in info.get("files", [])}

    # Also check Central Hub (`~/.skills/global/<norm>` and `~/.skills/repos/*/<norm>`) so skills with all 3 agents OFF are still viewable!
    hub_root = store.hub_dir()
    hub_candidates: list[tuple[str, str, Path]] = [("hub", "Global Hub (~/.skills/global)", hub_root / "global" / skill_norm)]
    repos_dir = hub_root / "repos"
    if repos_dir.is_dir():
        for rdir in sorted(repos_dir.iterdir()):
            if rdir.is_dir():
                hub_candidates.append((f"hub-{rdir.name}", f"Repo Hub ({rdir.name})", rdir / skill_norm))

    desc = skill["description"] if skill else ""
    for h_ws, h_label, h_path in hub_candidates:
        if not h_path.is_dir():
            continue
        hinfo = read_skill_entry(h_path, include_content=True)
        if not hinfo or hinfo["broken"]:
            continue
        if not desc and hinfo["description"]:
            desc = hinfo["description"]
        slot_key = f"{h_ws}:hub"
        slots.append({
            "key": slot_key,
            "workspace": h_ws,
            "workspace_label": h_label,
            "tool": "hub",
            "tool_label": "Central Hub",
            "name": hinfo["name"],
            "path": hinfo["path"],
            "md5": hinfo["md5"],
            "mtime": hinfo["mtime"],
            "mtime_iso": hinfo["mtime_iso"],
            "is_symlink": False,
            "symlink_target": None,
            "linked_to": None,
            "is_newest": False,
        })
        contents[slot_key] = {f["rel"]: f.get("content", "") for f in hinfo.get("files", [])}

    if not slots:
        return {"error": f"Skill '{skill_norm}' not found"}

    max_mt = max((s["mtime"] for s in slots), default=0.0)
    for s in slots:
        if max_mt > 0 and abs(s["mtime"] - max_mt) < 1.0:
            s["is_newest"] = True

    slots.sort(key=lambda s: (-s["mtime"], s["workspace"], s["tool"]))
    return {
        "skill": skill_norm,
        "canonical": skill_norm,
        "description": desc,
        "slots": slots,
        "contents": contents,
    }


def get_skill_view_payload(
    store: ConfigStore,
    skill_norm: str,
    workspace_id: str | None = None,
    tool_id: str | None = None,
) -> dict[str, Any]:
    """Return full file contents for inspecting a skill (works even for single-copy skills)."""
    diff_data = get_skill_diff_payload(store, skill_norm)
    if "error" in diff_data:
        return diff_data

    slots = diff_data["slots"]
    if not slots:
        return {"error": f"No readable files found for skill '{skill_norm}'"}

    selected = None
    if workspace_id and tool_id:
        key = f"{workspace_id}:{tool_id}"
        selected = next((s for s in slots if s["key"] == key), None)
    if selected is None and workspace_id:
        selected = next((s for s in slots if s["workspace"] == workspace_id), None)
    if selected is None:
        selected = slots[0]

    file_map = diff_data["contents"].get(selected["key"], {})
    files = [{"rel": rel, "content": content, "lines": content.count("\n") + 1} for rel, content in sorted(file_map.items())]
    # Put SKILL.md first
    files.sort(key=lambda f: (0 if f["rel"].lower() == "skill.md" else 1, f["rel"]))

    return {
        "skill": skill_norm,
        "canonical": diff_data["canonical"],
        "description": diff_data["description"],
        "selected": selected,
        "files": files,
        "slots": slots,
    }


def get_workspace_inspect_payload(
    store: ConfigStore,
    workspace_id: str,
    tool_id: str | None = None,
) -> dict[str, Any]:
    """Return detailed skill list inside a workspace, with comparison against Main Repo (for worktrees)."""
    scan = scan_all(store, include_content=False)
    ws_map = {w["id"]: w for w in scan["_raw_workspaces"]}
    ws = ws_map.get(workspace_id)
    if not ws:
        return {"error": f"Workspace '{workspace_id}' not found"}

    primary_tool = scan["primary_tool"]
    active_tool = tool_id if (tool_id and tool_id in ws["tools"]) else primary_tool

    # Determine peer main repo if this is a worktree (or worktrees if this is main)
    main_ws = None
    rg = None
    if ws.get("repo_group"):
        rg = next((g for g in scan["repo_groups"] if g["name"] == ws["repo_group"]), None)
        if rg and rg["main_id"] in ws_map and rg["main_id"] != ws["id"]:
            main_ws = ws_map[rg["main_id"]]

    main_slot_by_norm: dict[str, dict[str, Any]] = {}
    if main_ws and active_tool in main_ws["tools"]:
        for sinfo in main_ws["tools"][active_tool]["skills"].values():
            if not sinfo["broken"]:
                n = sinfo["norm"]
                if n not in main_slot_by_norm or sinfo["name"] == n:
                    main_slot_by_norm[n] = sinfo

    # Collect all skills present in active_tool of this workspace (plus main-only skills if worktree)
    ws_slot = ws["tools"][active_tool]
    ws_by_norm: dict[str, dict[str, Any]] = {}
    for sinfo in ws_slot["skills"].values():
        n = sinfo["norm"]
        if n not in ws_by_norm or sinfo["name"] == n:
            ws_by_norm[n] = sinfo

    # Also know which other enabled tools in the same workspace have each skill
    all_norms = sorted(set(ws_by_norm.keys()) | set(main_slot_by_norm.keys()))
    items: list[dict[str, Any]] = []

    for n in all_norms:
        local = ws_by_norm.get(n)
        main_s = main_slot_by_norm.get(n)

        # Comparison status vs main repo
        if main_ws is None:
            vs_main = "local"
        elif local and not main_s:
            vs_main = "only_here"
        elif main_s and not local:
            vs_main = "main_only"
        elif local and main_s:
            if local["broken"]:
                vs_main = "broken"
            elif local["md5"] == main_s["md5"]:
                vs_main = "same"
            elif local["mtime"] > main_s["mtime"] + 2:
                vs_main = "newer"
            else:
                vs_main = "behind"
        else:
            vs_main = "local"

        # Check other tools in same workspace
        tool_presence: dict[str, dict[str, Any]] = {}
        for tid, tslot in ws["tools"].items():
            match = next((s for s in tslot["skills"].values() if s["norm"] == n and not s["broken"]), None)
            if match:
                tool_presence[tid] = {
                    "md5": match["md5"],
                    "is_symlink": match["is_symlink"],
                    "mtime_iso": match["mtime_iso"],
                    "same_as_active": bool(local and not local["broken"] and match["md5"] == local["md5"]),
                }

        ref = local or main_s
        items.append({
            "norm": n,
            "name": ref["name"] if ref else n,
            "description": ref["description"] if ref else "",
            "in_workspace": bool(local and not local["broken"]),
            "in_main": bool(main_s),
            "vs_main": vs_main,
            "local": {
                "name": local["name"],
                "md5": local["md5"],
                "mtime": local["mtime"],
                "mtime_iso": local["mtime_iso"],
                "lines": local["lines"],
                "files_count": local["files_count"],
                "is_symlink": local["is_symlink"],
                "symlink_target": local["symlink_target"],
                "broken": local["broken"],
            } if local else None,
            "main": {
                "name": main_s["name"],
                "md5": main_s["md5"],
                "mtime": main_s["mtime"],
                "mtime_iso": main_s["mtime_iso"],
                "lines": main_s["lines"],
                "files_count": main_s["files_count"],
            } if main_s else None,
            "tools": tool_presence,
        })

    # Sort: only_here & newer first, then behind, then same, then main_only
    order = {"only_here": 0, "newer": 1, "behind": 2, "broken": 3, "local": 4, "same": 5, "main_only": 6}
    items.sort(key=lambda x: (order.get(x["vs_main"], 9), -(x["local"]["mtime"] if x["local"] else 0), x["norm"]))

    return {
        "workspace": {
            "id": ws["id"],
            "label": ws["label"],
            "path": ws["path"],
            "type": ws["type"],
            "branch": ws["branch"],
            "repo_group": ws["repo_group"],
            "is_main_repo": ws["is_main_repo"],
        },
        "main_workspace": {
            "id": main_ws["id"],
            "label": main_ws["label"],
        } if main_ws else None,
        "active_tool": active_tool,
        "tools": scan["tools"],
        "items": items,
    }


def get_global_audit_payload(store: ConfigStore, scan_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Audit every Global skill and find all local copies across repos, worktrees, and tools.

    Helps answer: 'I maintain this skill in Global — which repos/worktrees still have a copy,
    did I edit any worktree copy newer than Global and forget to pull it back, or is an old
    local copy shadowing Global?'
    """
    scan = scan_data or scan_all(store, include_content=False)
    workspaces = scan["_raw_workspaces"]
    primary_tool = scan["primary_tool"]
    global_ws = next((w for w in workspaces if w["id"] == "global"), None)

    if not global_ws:
        return {
            "primary_tool": primary_tool,
            "tools": scan["tools"],
            "summary": {
                "total_global_skills": 0,
                "skills_with_local_copies": 0,
                "skills_clean": 0,
                "local_copies_total": 0,
                "local_newer_count": 0,
                "local_older_count": 0,
                "local_differs_count": 0,
                "local_same_count": 0,
                "global_internal_drift_count": 0,
            },
            "skills": [],
        }

    # 1. Collect all Global skills across all enabled tools
    global_by_norm: dict[str, dict[str, dict[str, Any]]] = {}
    for tid, slot in global_ws["tools"].items():
        for sinfo in slot["skills"].values():
            if sinfo["broken"]:
                continue
            n = sinfo["norm"]
            bucket = global_by_norm.setdefault(n, {})
            if tid not in bucket or sinfo["name"] == n:
                bucket[tid] = sinfo

    # 2. Scan all non-global workspaces for copies matching any Global skill norm
    skills_out: list[dict[str, Any]] = []
    local_newer_total = 0
    local_older_total = 0
    local_differs_total = 0
    local_same_total = 0
    global_drift_total = 0

    for norm in sorted(global_by_norm.keys()):
        gtools = global_by_norm[norm]
        # Canonical global reference: primary tool if present, else newest global tool copy
        if primary_tool in gtools:
            ref_tool = primary_tool
        else:
            ref_tool = max(gtools.keys(), key=lambda tid: gtools[tid]["mtime"])
        ref_info = gtools[ref_tool]

        # Check if multiple Global tools disagree internally
        g_md5s = {info["md5"] for info in gtools.values()}
        global_tools_differ = len(g_md5s) > 1
        if global_tools_differ:
            global_drift_total += 1

        global_copies = {
            tid: {
                "name": info["name"],
                "path": info["path"],
                "md5": info["md5"],
                "mtime": info["mtime"],
                "mtime_iso": info["mtime_iso"],
                "lines": info["lines"],
                "files_count": info["files_count"],
                "is_symlink": info["is_symlink"],
                "symlink_target": info["symlink_target"],
            }
            for tid, info in gtools.items()
        }

        local_copies: list[dict[str, Any]] = []
        for ws in workspaces:
            if ws["id"] == "global":
                continue
            for tid, slot in ws["tools"].items():
                for sinfo in slot["skills"].values():
                    if sinfo["norm"] != norm:
                        continue
                    # Compare against same tool in Global if Global has it; otherwise canonical Global ref
                    cmp_tool = tid if tid in gtools else ref_tool
                    cmp_ref = gtools[cmp_tool]
                    if sinfo["broken"]:
                        relation = "broken"
                    elif sinfo["md5"] == cmp_ref["md5"]:
                        relation = "same"
                        local_same_total += 1
                    elif sinfo["mtime"] > cmp_ref["mtime"] + 2:
                        relation = "local_newer"
                        local_newer_total += 1
                    elif cmp_ref["mtime"] > sinfo["mtime"] + 2:
                        relation = "local_older"
                        local_older_total += 1
                    else:
                        relation = "differs"
                        local_differs_total += 1

                    local_copies.append({
                        "workspace": ws["id"],
                        "workspace_label": ws["label"],
                        "workspace_type": ws["type"],
                        "repo_group": ws["repo_group"],
                        "branch": ws["branch"],
                        "tool": tid,
                        "name": sinfo["name"],
                        "path": sinfo["path"],
                        "md5": sinfo["md5"],
                        "mtime": sinfo["mtime"],
                        "mtime_iso": sinfo["mtime_iso"],
                        "lines": sinfo["lines"],
                        "files_count": sinfo["files_count"],
                        "is_symlink": sinfo["is_symlink"],
                        "symlink_target": sinfo["symlink_target"],
                        "broken": sinfo["broken"],
                        "relation": relation,
                        "ref_tool": cmp_tool,
                        "ref_mtime_iso": cmp_ref["mtime_iso"],
                        "ref_md5": cmp_ref["md5"],
                    })

        rel_rank = {"local_newer": 0, "differs": 1, "local_older": 2, "broken": 3, "same": 4}
        local_copies.sort(key=lambda c: (rel_rank.get(c["relation"], 9), -c["mtime"], c["workspace"], c["tool"]))

        has_newer = any(c["relation"] == "local_newer" for c in local_copies)
        has_older = any(c["relation"] in ("local_older", "differs") for c in local_copies)
        has_same = any(c["relation"] == "same" for c in local_copies)

        skills_out.append({
            "norm": norm,
            "description": ref_info["description"],
            "ref_tool": ref_tool,
            "ref_mtime": ref_info["mtime"],
            "ref_mtime_iso": ref_info["mtime_iso"],
            "ref_md5": ref_info["md5"],
            "global_tools": global_copies,
            "global_tools_differ": global_tools_differ,
            "local_copies": local_copies,
            "local_count": len(local_copies),
            "has_local_newer": has_newer,
            "has_local_older": has_older,
            "has_local_same": has_same,
        })

    # Sort skills: forgotten newer worktree edits first -> stale local overrides -> identical redundant -> global drift -> clean
    def _skill_rank(s: dict[str, Any]) -> tuple[int, int, str]:
        if s["has_local_newer"]:
            tier = 0
        elif s["has_local_older"]:
            tier = 1
        elif s["local_count"] > 0:
            tier = 2
        elif s["global_tools_differ"]:
            tier = 3
        else:
            tier = 4
        return (tier, -s["local_count"], s["norm"])

    skills_out.sort(key=_skill_rank)
    with_local = sum(1 for s in skills_out if s["local_count"] > 0)

    return {
        "primary_tool": primary_tool,
        "tools": scan["tools"],
        "summary": {
            "total_global_skills": len(skills_out),
            "skills_with_local_copies": with_local,
            "skills_clean": len(skills_out) - with_local,
            "local_copies_total": sum(s["local_count"] for s in skills_out),
            "local_newer_count": local_newer_total,
            "local_older_count": local_older_total,
            "local_differs_count": local_differs_total,
            "local_same_count": local_same_total,
            "global_internal_drift_count": global_drift_total,
        },
        "skills": skills_out,
    }
