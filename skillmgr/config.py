"""Configuration management: 3 active agents (CodeBuddy, Claude Code, Antigravity), Hub path, and scan roots."""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path
from typing import Any

HOME = Path.home()
DEFAULT_PORT = 8666
DEFAULT_HUB_DIR = HOME / ".skills"
# Settings and backups live outside the program folder, so upgrading or uninstalling never deletes them.
DEFAULT_DATA_DIR = HOME / ".skill-switchboard"

# Built-in agent tool profiles.
# Active defaults: CodeBuddy, Claude Code, Antigravity (Gemini).
# Optional tools (e.g. Cursor) are disabled by default and can be enabled in Settings;
# any other agent can be added there with its own global/project skills directory.
DEFAULT_TOOLS: dict[str, dict[str, Any]] = {
    "codebuddy": {
        "id": "codebuddy",
        "label": "CodeBuddy",
        "short": "CB",
        "color": "#2563eb",
        "bg": "#eff6ff",
        "global_dir": "~/.codebuddy/skills",
        "project_dir": ".codebuddy/skills",
        "enabled": True,
    },
    "claude": {
        "id": "claude",
        "label": "Claude Code",
        "short": "CL",
        "color": "#d97706",
        "bg": "#fffbeb",
        "global_dir": "~/.claude/skills",
        "project_dir": ".claude/skills",
        "enabled": True,
    },
    "gemini": {
        "id": "gemini",
        "label": "Antigravity",
        "short": "AGY",
        "color": "#7c3aed",
        "bg": "#f5f3ff",
        "global_dir": "~/.gemini/config/skills",
        "global_manifest": "~/.gemini/config/skills.json",
        "project_dir": ".agents/skills",
        "project_manifest": ".agents/skills.json",
        "enabled": True,
    },
    "cursor": {
        "id": "cursor",
        "label": "Cursor (Legacy)",
        "short": "CU",
        "color": "#059669",
        "bg": "#ecfdf5",
        "global_dir": "~/.cursor/skills",
        "project_dir": ".cursor/skills",
        "enabled": False,
    },
}


# Common places people keep their repositories; only the ones that exist become default scan roots.
# Your own roots live in `~/.skill-switchboard/skill_manager_config.json` (add them from Settings).
DEFAULT_SCAN_ROOT_CANDIDATES = ("code", "projects", "src", "dev", "workspace", "Developer", "Documents/GitHub")


def default_scan_roots() -> list[str]:
    return [str(HOME / rel) for rel in DEFAULT_SCAN_ROOT_CANDIDATES if (HOME / rel).is_dir()]


def default_config() -> dict[str, Any]:
    return {
        "version": 3,
        "hub_dir": str(DEFAULT_HUB_DIR),
        "primary_tool": "codebuddy",
        "default_cross_tool_mode": "copy",
        "default_worktree_mode": "copy",
        "scan_roots": default_scan_roots(),
        # How many folder levels below each scan root to look for repositories (1 = direct children only).
        "scan_depth": 3,
        "tools": copy.deepcopy(DEFAULT_TOOLS),
        "custom_projects": {},
        "hidden_workspaces": [],
        "dismissed_inbox_ids": [],
        "categories": {},
        "sync_rules": [],
        "max_backups": 40,
    }


class ConfigStore:
    """Manages persistent JSON config with seamless migration from v1/v2 files."""

    def __init__(self, base_dir: Path | str):
        self.base_dir = Path(base_dir).resolve()
        self.config_file = self.base_dir / "skill_manager_config.json"
        self.legacy_projects_file = self.base_dir / "skill_projects.json"
        self.legacy_categories_file = self.base_dir / "skill_categories.json"
        self.backups_dir = self.base_dir / ".backups"

    def load(self) -> dict[str, Any]:
        cfg = default_config()
        if self.config_file.exists():
            try:
                stored = json.loads(self.config_file.read_text(encoding="utf-8"))
                self._merge_stored(cfg, stored)
            except (json.JSONDecodeError, OSError):
                pass
        else:
            self._migrate_legacy(cfg)
        return cfg

    def _merge_stored(self, base: dict[str, Any], stored: dict[str, Any]) -> None:
        stored_ver = int(stored.get("version", 2))
        for key in (
            "hub_dir",
            "primary_tool",
            "default_cross_tool_mode",
            "default_worktree_mode",
            "scan_roots",
            "scan_depth",
            "custom_projects",
            "hidden_workspaces",
            "dismissed_inbox_ids",
            "categories",
            "sync_rules",
            "max_backups",
        ):
            if key in stored:
                base[key] = stored[key]

        if isinstance(stored.get("tools"), dict):
            merged_tools = copy.deepcopy(DEFAULT_TOOLS)
            for tid, tdata in stored["tools"].items():
                if tid == "agents":
                    # v2 had separate `agents` entry; v3 unifies `.agents/skills` into `gemini` (Antigravity)
                    continue
                if tid in merged_tools and isinstance(tdata, dict):
                    # When upgrading v2 -> v3, ensure gemini gets v3 paths/labels & cursor defaults off
                    if stored_ver < 3 and tid == "gemini":
                        continue
                    if stored_ver < 3 and tid == "cursor":
                        continue
                    merged_tools[tid].update(tdata)
                    # Always preserve manifest keys from DEFAULT_TOOLS if missing in stored
                    for mf_key in ("global_manifest", "project_manifest"):
                        if mf_key in DEFAULT_TOOLS[tid] and mf_key not in merged_tools[tid]:
                            merged_tools[tid][mf_key] = DEFAULT_TOOLS[tid][mf_key]
                elif isinstance(tdata, dict):
                    merged_tools[tid] = tdata
            base["tools"] = merged_tools

    def _migrate_legacy(self, cfg: dict[str, Any]) -> None:
        """Read v1 skill_projects.json and skill_categories.json without deleting them."""
        if self.legacy_categories_file.exists():
            try:
                cats = json.loads(self.legacy_categories_file.read_text(encoding="utf-8"))
                if isinstance(cats, dict):
                    cfg["categories"] = cats
            except (json.JSONDecodeError, OSError):
                pass

        if self.legacy_projects_file.exists():
            try:
                legacy = json.loads(self.legacy_projects_file.read_text(encoding="utf-8"))
                projs = legacy.get("projects", {}) if isinstance(legacy, dict) else {}
                hidden = []
                custom = {}
                for name, pcfg in projs.items():
                    if not isinstance(pcfg, dict) or name == "global":
                        continue
                    if pcfg.get("hidden"):
                        hidden.append(name)
                    path = pcfg.get("path", "")
                    if path:
                        p = Path(path).expanduser()
                        if p.name == "skills" and p.parent.name.startswith("."):
                            p = p.parent.parent
                        custom[name] = {
                            "path": str(p),
                            "label": pcfg.get("label") or name,
                        }
                cfg["hidden_workspaces"] = sorted(set(hidden))
                cfg["custom_projects"] = custom
            except (json.JSONDecodeError, OSError):
                pass

    def save(self, cfg: dict[str, Any]) -> None:
        cfg["version"] = 3
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_file)

    def hub_dir(self, cfg: dict[str, Any] | None = None) -> Path:
        cfg = cfg or self.load()
        return Path(cfg.get("hub_dir") or DEFAULT_HUB_DIR).expanduser()

    def enabled_tools(self, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        cfg = cfg or self.load()
        return [t for t in cfg["tools"].values() if t.get("enabled", True)]

    def get_tool(self, tool_id: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
        cfg = cfg or self.load()
        return cfg["tools"].get(tool_id)


_CONFIG_FILES = ("skill_manager_config.json", "skill_projects.json", "skill_categories.json")


def migrate_checkout_data(checkout_dir: Path, data_dir: Path) -> None:
    """Copy settings and backups that older versions kept inside the checkout into `data_dir`, once.

    The originals are left alone, and nothing already in `data_dir` is overwritten.
    """
    checkout_dir, data_dir = checkout_dir.resolve(), data_dir.resolve()
    configs = [checkout_dir / name for name in _CONFIG_FILES if (checkout_dir / name).is_file()]
    old_backups = checkout_dir / ".backups"
    backups = [d for d in old_backups.iterdir() if d.is_dir()] if old_backups.is_dir() else []
    if checkout_dir == data_dir or not (configs or backups):
        return

    # Remember migrated checkouts, so backups pruned later are not copied back in.
    marker = data_dir / "migrated_from.json"
    done = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else []
    if str(checkout_dir) in done:
        return

    (data_dir / ".backups").mkdir(parents=True, exist_ok=True)
    # Copy next to the target, then rename: an interrupted run never leaves a half-copied backup in the list.
    partial = data_dir / ".migrating"
    for src in backups:
        dst = data_dir / ".backups" / src.name
        if dst.exists():
            continue
        shutil.rmtree(partial, ignore_errors=True)
        shutil.copytree(src, partial, symlinks=True)
        partial.rename(dst)

    keep_existing = any((data_dir / name).exists() for name in _CONFIG_FILES)
    if not keep_existing:
        for src in configs:
            shutil.copy2(src, data_dir / src.name)
    marker.write_text(json.dumps([*done, str(checkout_dir)], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # stderr, so that `--json` output stays parseable
    print(f"Copied backups and settings from {checkout_dir} to {data_dir} (originals kept).", file=sys.stderr)
    if keep_existing and configs:
        print(f"Settings already existed in {data_dir}; those in {checkout_dir} were not copied.", file=sys.stderr)


def open_store(base_dir: Path | str | None = None, checkout_dir: Path | None = None) -> ConfigStore:
    """Store in `base_dir`, or in the user data directory (bringing over data from an old checkout first)."""
    if base_dir:
        return ConfigStore(base_dir)
    if checkout_dir:
        migrate_checkout_data(checkout_dir, DEFAULT_DATA_DIR)
    return ConfigStore(DEFAULT_DATA_DIR)
