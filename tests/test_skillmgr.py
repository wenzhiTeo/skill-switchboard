"""Comprehensive automated tests for Skill Switchboard (runs in isolated temp dirs)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skillmgr.cli import main as cli_main
from skillmgr.config import ConfigStore
from skillmgr.doctor import run_doctor
from skillmgr.scanner import get_global_audit_payload, get_skill_diff_payload, scan_all
from skillmgr.server import SkillManagerAPI, create_server
from skillmgr.sync import (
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


def _write_skill(skills_dir: Path, name: str, content: str, extra_files: dict[str, str] | None = None, mtime: float | None = None) -> Path:
    sdir = skills_dir / name
    sdir.mkdir(parents=True, exist_ok=True)
    main_md = sdir / "SKILL.md"
    main_md.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(main_md, (mtime, mtime))
    for rel, text in (extra_files or {}).items():
        p = sdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
    return sdir


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


class SkillManagerV2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg_dir = self.base / "config"
        self.fake_home = self.base / "home"
        self.code_root = self.base / "code_folder"
        self.cfg_dir.mkdir()
        self.fake_home.mkdir()
        self.code_root.mkdir()

        # Global tool dirs
        self.g_cb = self.fake_home / ".codebuddy" / "skills"
        self.g_cl = self.fake_home / ".claude" / "skills"
        self.g_cu = self.fake_home / ".cursor" / "skills"
        self.g_gm = self.fake_home / ".gemini" / "config" / "skills"
        self.g_cb.mkdir(parents=True)
        self.g_cl.mkdir(parents=True)

        # Create a real git repo `app-a` with gitignored .codebuddy/.claude + TWO worktrees:
        # 1) sibling worktree `app-a-wt1`
        # 2) nested worktree `app-a.worktrees/feat-x` (like my-app.worktrees/feature-x!)
        self.repo_a = self.code_root / "app-a"
        self.repo_a.mkdir()
        _git(self.repo_a, "init", "-b", "main")
        (self.repo_a / ".gitignore").write_text(".codebuddy\n.claude\n", encoding="utf-8")
        (self.repo_a / "README.md").write_text("# App A\n", encoding="utf-8")
        _git(self.repo_a, "add", ".")
        _git(self.repo_a, "commit", "-m", "init")

        self.wt_sibling = self.code_root / "app-a-wt1"
        _git(self.repo_a, "worktree", "add", "-b", "feat/wt1", str(self.wt_sibling))

        wt_container = self.code_root / "app-a.worktrees"
        wt_container.mkdir()
        self.wt_nested = wt_container / "feat-x"
        _git(self.repo_a, "worktree", "add", "-b", "feat/nested", str(self.wt_nested))

        # Create a second git repo `tracked-repo` where .codebuddy and .claude ARE git-tracked
        self.repo_tracked = self.code_root / "tracked-repo"
        self.repo_tracked.mkdir()
        _git(self.repo_tracked, "init", "-b", "main")
        _write_skill(
            self.repo_tracked / ".codebuddy" / "skills",
            "team-review",
            "---\ndescription: Team review guide\n---\n# Team Review\n",
        )
        (self.repo_tracked / ".claude" / "skills").mkdir(parents=True, exist_ok=True)
        (self.repo_tracked / ".claude" / "skills" / ".gitkeep").write_text("", encoding="utf-8")
        _git(self.repo_tracked, "add", "-f", ".")
        _git(self.repo_tracked, "commit", "-m", "track codebuddy and claude skills")

        # Populate skills
        now = time.time()
        _write_skill(self.g_cb, "sql-query", "---\ndescription: Global SQL helper\n---\n# SQL v2\n", mtime=now - 100)
        _write_skill(self.g_cb, "dev-knowledge", "# Dev Knowledge\n", mtime=now - 200)

        # In repo_a (.codebuddy): api-create (older), code-review (newer), plus a copy matching global
        _write_skill(
            self.repo_a / ".codebuddy" / "skills",
            "api-create",
            "---\ndescription: Create API\n---\n# API Create v1\n",
            extra_files={"references/rules.md": "rule v1\n"},
            mtime=now - 500,
        )
        _write_skill(
            self.repo_a / ".codebuddy" / "skills",
            "code-review",
            "# Code Review Main v2\n",
            mtime=now - 50,
        )
        _write_skill(
            self.repo_a / ".codebuddy" / "skills",
            "dev-knowledge",
            "# Dev Knowledge\n",
            mtime=now - 200,
        )

        # In repo_a (.claude): symlink api-create + stale duplicate api_create + broken symlink + ghost dir!
        cl_a = self.repo_a / ".claude" / "skills"
        cl_a.mkdir(parents=True)
        (cl_a / "api-create").symlink_to("../../.codebuddy/skills/api-create")
        _write_skill(cl_a, "api_create", "# Old underscore api_create\n", mtime=now - 1000)
        (cl_a / "dead-skill").symlink_to("../../.codebuddy/skills/does-not-exist")
        (cl_a / "hollow-leftover").mkdir()

        # In wt_sibling (.codebuddy): NEWER api-create, older code-review, and wt-only skill
        _write_skill(
            self.wt_sibling / ".codebuddy" / "skills",
            "api-create",
            "---\ndescription: Create API\n---\n# API Create v2 from WT\n",
            extra_files={"references/rules.md": "rule v2\n"},
            mtime=now - 10,
        )
        _write_skill(
            self.wt_sibling / ".codebuddy" / "skills",
            "code-review",
            "# Code Review Old v1\n",
            mtime=now - 600,
        )
        _write_skill(
            self.wt_sibling / ".codebuddy" / "skills",
            "wt_only_skill",
            "# Worktree Only Skill\n",
            mtime=now - 20,
        )

        # Also add a NEWER sql-query copy in wt_sibling (simulating forgotten worktree edit to a Global skill!)
        _write_skill(
            self.wt_sibling / ".codebuddy" / "skills",
            "sql-query",
            "---\ndescription: Global SQL helper\n---\n# SQL v3 edited in worktree\n",
            mtime=now - 5,
        )

        # wt_nested intentionally has NO .codebuddy/skills or .claude/skills yet!

        # Configure ConfigStore pointing to temp paths (never read/touch real ~ files!)
        self.store = ConfigStore(self.cfg_dir)
        cfg = self.store.load()
        cfg["hub_dir"] = str(self.fake_home / ".skills")
        cfg["scan_roots"] = [str(self.code_root)]
        cfg["tools"]["codebuddy"]["global_dir"] = str(self.g_cb)
        cfg["tools"]["claude"]["global_dir"] = str(self.g_cl)
        cfg["tools"]["cursor"]["global_dir"] = str(self.g_cu)
        cfg["tools"]["cursor"]["enabled"] = True
        cfg["tools"]["gemini"]["global_dir"] = str(self.g_gm)
        cfg["tools"]["gemini"]["global_manifest"] = str(self.fake_home / ".gemini" / "config" / "skills.json")
        self.store.save(cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_discovery_includes_nested_and_empty_worktrees_and_git_status(self) -> None:
        scan = scan_all(self.store)
        ws_by_id = {w["id"]: w for w in scan["workspaces"]}

        # Must discover Global + app-a + app-a-wt1 + nested app-a/feat-x + tracked-repo!
        self.assertIn("global", ws_by_id)
        self.assertIn("app-a", ws_by_id)
        self.assertIn("app-a-wt1", ws_by_id)
        self.assertIn("app-a/feat-x", ws_by_id)
        self.assertIn("tracked-repo", ws_by_id)

        # Verify repo grouping & branch info
        rg_a = next(g for g in scan["repo_groups"] if g["name"] == "app-a")
        self.assertEqual(rg_a["main_id"], "app-a")
        self.assertEqual(set(rg_a["worktree_ids"]), {"app-a-wt1", "app-a/feat-x"})
        self.assertEqual(ws_by_id["app-a/feat-x"]["branch"], "feat/nested")

        # Verify git tracked vs ignored status
        self.assertEqual(ws_by_id["app-a"]["tools"]["codebuddy"]["git"]["mode"], "ignored")
        self.assertEqual(ws_by_id["tracked-repo"]["tools"]["codebuddy"]["git"]["mode"], "tracked")

        # Verify broken symlink & same-dir duplicate detected
        cl_slot = ws_by_id["app-a"]["tools"]["claude"]
        self.assertEqual(cl_slot["broken_count"], 1)
        self.assertEqual(len(cl_slot["same_dir_duplicates"]), 1)
        self.assertEqual(cl_slot["same_dir_duplicates"][0]["norm"], "api-create")

    def test_02_doctor_detects_all_issue_categories(self) -> None:
        doc = run_doctor(self.store)
        cats = set(doc["by_category"].keys())
        self.assertIn("broken_symlink", cats)
        self.assertIn("ghost_dir", cats)
        self.assertIn("naming", cats)
        self.assertIn("cross_tool_drift", cats)
        self.assertIn("worktree_drift", cats)
        self.assertIn("global_shadow", cats)
        # Bilingual fields present on all doctor issues
        for iss in doc["issues"]:
            self.assertTrue(iss.get("title") and iss.get("title_zh"))
            self.assertTrue(iss.get("detail") and iss.get("detail_zh"))

        # Clean ghost dir and verify removal
        gh_res = clean_ghost_dirs(self.store, workspace_id="app-a", tool_id="claude", dry_run=False)
        self.assertEqual(gh_res["actionable_count"], 1)
        self.assertFalse((self.repo_a / ".claude" / "skills" / "hollow-leftover").exists())

    def test_03_sync_single_skill_creates_missing_targets_and_rolls_back(self) -> None:
        # Push api-create from app-a-wt1:codebuddy -> app-a/feat-x:codebuddy (MISSING!) & app-a:codebuddy (OVERWRITE)
        dry = sync_single_skill(
            self.store,
            "api-create",
            "app-a-wt1",
            "codebuddy",
            targets=[
                {"workspace": "app-a/feat-x", "tool": "codebuddy"},
                {"workspace": "app-a", "tool": "codebuddy"},
            ],
            mode="copy",
            dry_run=True,
        )
        self.assertEqual(dry["actionable_count"], 2)
        self.assertFalse((self.wt_nested / ".codebuddy" / "skills" / "api-create").exists())

        res = sync_single_skill(
            self.store,
            "api-create",
            "app-a-wt1",
            "codebuddy",
            targets=[
                {"workspace": "app-a/feat-x", "tool": "codebuddy"},
                {"workspace": "app-a", "tool": "codebuddy"},
            ],
            mode="copy",
            dry_run=False,
        )
        self.assertTrue(res["ok"])
        self.assertIsNotNone(res["snapshot_id"])
        # Newly created target exists & has sub-directory file!
        self.assertTrue((self.wt_nested / ".codebuddy" / "skills" / "api-create" / "references" / "rules.md").is_file())
        self.assertIn("v2 from WT", (self.repo_a / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text())

        # Rollback restores BOTH overwritten app-a AND removes newly created app-a/feat-x!
        rb = BackupManager(self.store).rollback(res["snapshot_id"])
        self.assertTrue(rb["ok"])
        self.assertIn("API Create v1", (self.repo_a / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text())
        self.assertFalse((self.wt_nested / ".codebuddy" / "skills" / "api-create").exists())

    def test_04_cross_tool_sync_smart_mode_and_symlink_safety(self) -> None:
        # Auto mode on app-a (git-ignored) should SYMLINK .claude -> ../../.codebuddy/skills/<name>
        # AND clean up shadowed underscore duplicate `api_create`!
        # Auto mode on tracked-repo (git-tracked) should COPY instead of symlink!
        res = sync_cross_tools(
            self.store,
            workspace_ids=["global", "app-a", "tracked-repo"],
            source_tool="codebuddy",
            target_tools=["claude"],
            mode="auto",
            dry_run=False,
        )
        self.assertTrue(res["ok"])

        # Global claude got symlinks
        self.assertTrue((self.g_cl / "sql-query").is_symlink())
        self.assertTrue((self.g_cl / "sql-query" / "SKILL.md").is_file())

        # app-a claude got relative symlinks & removed stale api_create duplicate
        cr_link = self.repo_a / ".claude" / "skills" / "code-review"
        self.assertTrue(cr_link.is_symlink())
        self.assertEqual(os.readlink(cr_link), "../../.codebuddy/skills/code-review")
        self.assertFalse((self.repo_a / ".claude" / "skills" / "api_create").exists())

        # tracked-repo claude got a physical COPY (because .codebuddy is tracked; wait .claude is untracked -> auto uses copy!)
        tr_cl = self.repo_tracked / ".claude" / "skills" / "team-review"
        self.assertTrue(tr_cl.is_dir() and not tr_cl.is_symlink())

        # Re-running dry-run should report 0 actionable (idempotent!)
        recheck = sync_cross_tools(
            self.store,
            workspace_ids=["global", "app-a", "tracked-repo"],
            source_tool="codebuddy",
            target_tools=["claude"],
            mode="auto",
            dry_run=True,
        )
        self.assertEqual(recheck["actionable_count"], 0)

    def test_05_repo_worktree_sync_and_merge_newest(self) -> None:
        # Selective cherry-pick sync from wt_sibling -> repo_a (ONLY wt-only-skill, leaving code-review untouched!)
        sel_res = sync_repo_worktrees(
            self.store,
            "app-a",
            source_ws_id="app-a-wt1",
            target_ws_ids=["app-a"],
            tools=["codebuddy"],
            skills=["wt-only-skill"],
            mode="copy",
            dry_run=False,
        )
        self.assertTrue(sel_res["ok"])
        self.assertEqual(sel_res["actionable_count"], 1)
        self.assertTrue((self.repo_a / ".codebuddy" / "skills" / "wt-only-skill" / "SKILL.md").is_file())
        # api-create in repo_a was NOT overwritten because it wasn't selected!
        self.assertIn("API Create v1", (self.repo_a / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text())

        # Smart merge newest across app-a, app-a-wt1, app-a/feat-x:
        # - api-create: wt1 is newer (v2) -> should win everywhere
        # - code-review: main repo_a is newer (v2) -> should win everywhere
        # - wt-only-skill: wt1 has it -> should propagate to main & nested wt (normalized to kebab-case!)
        res = sync_repo_merge_newest(self.store, "app-a", tools=["codebuddy"], mode="copy", dry_run=False)
        self.assertTrue(res["ok"])
        for ws_root in (self.repo_a, self.wt_sibling, self.wt_nested):
            self.assertIn("v2 from WT", (ws_root / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text())
            self.assertIn("Main v2", (ws_root / ".codebuddy" / "skills" / "code-review" / "SKILL.md").read_text())
        for ws_root in (self.repo_a, self.wt_nested):
            self.assertTrue((ws_root / ".codebuddy" / "skills" / "wt-only-skill" / "SKILL.md").is_file())

        # Directional Main -> Worktrees with also_align_tools=True creates .claude symlinks in nested worktree!
        res2 = sync_repo_worktrees(
            self.store,
            "app-a",
            source_ws_id="app-a",
            target_ws_ids=["app-a/feat-x"],
            tools=["codebuddy"],
            mode="copy",
            also_align_tools=True,
            align_target_tools=["claude"],
            dry_run=False,
        )
        self.assertTrue(res2["ok"])
        nested_cl = self.wt_nested / ".claude" / "skills" / "api-create"
        self.assertTrue(nested_cl.is_symlink())
        self.assertEqual(os.readlink(nested_cl), "../../.codebuddy/skills/api-create")

    def test_06_promote_to_global_and_cleanup_and_naming_and_broken(self) -> None:
        # Clean broken symlinks
        cb_res = clean_broken_symlinks(self.store, dry_run=False)
        self.assertEqual(cb_res["actionable_count"], 1)
        self.assertFalse((self.repo_a / ".claude" / "skills" / "dead-skill").is_symlink())

        # Fix naming
        nm_res = normalize_skill_naming(self.store, dry_run=False)
        self.assertGreaterEqual(nm_res["actionable_count"], 2)
        self.assertTrue((self.wt_sibling / ".codebuddy" / "skills" / "wt-only-skill").is_dir())
        self.assertFalse((self.wt_sibling / ".codebuddy" / "skills" / "wt_only_skill").exists())

        # Promote wt-only-skill to Global (codebuddy + symlink claude) & remove project copies
        pr_res = promote_skill_to_global(
            self.store,
            "wt-only-skill",
            "app-a-wt1",
            "codebuddy",
            global_tools=["codebuddy", "claude"],
            secondary_mode="symlink",
            remove_project_copies=True,
            dry_run=False,
        )
        self.assertTrue(pr_res["ok"])
        self.assertTrue((self.g_cb / "wt-only-skill" / "SKILL.md").is_file())
        self.assertTrue((self.g_cl / "wt-only-skill").is_symlink())
        self.assertFalse((self.wt_sibling / ".codebuddy" / "skills" / "wt-only-skill").exists())

    def test_07_declarative_sync_rules_and_diff_payload(self) -> None:
        diff = get_skill_diff_payload(self.store, "api-create")
        self.assertNotIn("error", diff)
        self.assertIn("app-a:codebuddy", diff["contents"])
        self.assertIn("app-a-wt1:codebuddy", diff["contents"])
        self.assertIn("references/rules.md", diff["contents"]["app-a:codebuddy"])

        # Add rules and run
        api = SkillManagerAPI(self.store)
        api.post_rules({
            "action": "save",
            "rule": {
                "name": "Global CB -> CL",
                "type": "cross_tool",
                "workspaces": ["global"],
                "source_tool": "codebuddy",
                "target_tools": ["claude"],
                "mode": "symlink",
            },
        })
        dry = run_sync_rules(self.store, dry_run=True)
        self.assertEqual(dry["rules_run"], 1)
        self.assertEqual(dry["actionable_count"], 2)
        applied = run_sync_rules(self.store, dry_run=False)
        self.assertTrue(applied["ok"])
        self.assertTrue((self.g_cl / "dev-knowledge").is_symlink())

    def test_08_http_server_and_cli_smoke(self) -> None:
        server = create_server(self.store, host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # Static assets
            for p in ("/", "/app.css", "/app.js", "/i18n.js"):
                with urlopen(f"http://127.0.0.1:{port}{p}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertGreater(len(resp.read()), 100)

            # GET /api/scan
            with urlopen(f"http://127.0.0.1:{port}/api/scan", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(data["summary"]["total_workspaces"], 4)
                self.assertIn("doctor", data)

            # GET /api/view (works even for single-copy skill like wt-only-skill!)
            with urlopen(f"http://127.0.0.1:{port}/api/view?skill=wt-only-skill&workspace=app-a-wt1&tool=codebuddy", timeout=5) as resp:
                vdata = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(vdata["canonical"], "wt-only-skill")
                self.assertIn("Worktree Only Skill", vdata["files"][0]["content"])

            # GET /api/workspace (inspects worktree skills vs Main Repo)
            with urlopen(f"http://127.0.0.1:{port}/api/workspace?id=app-a-wt1&tool=codebuddy", timeout=5) as resp:
                wdata = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(wdata["main_workspace"]["id"], "app-a")
                by_norm = {it["norm"]: it for it in wdata["items"]}
                self.assertEqual(by_norm["wt-only-skill"]["vs_main"], "only_here")
                self.assertEqual(by_norm["api-create"]["vs_main"], "newer")
                self.assertEqual(by_norm["code-review"]["vs_main"], "behind")
                self.assertEqual(by_norm["dev-knowledge"]["vs_main"], "main_only")

            # POST /api/sync/tools with selective skills filter + default copy mode
            req = Request(
                f"http://127.0.0.1:{port}/api/sync/tools",
                data=json.dumps({
                    "workspaces": ["global"],
                    "source_tool": "codebuddy",
                    "target_tools": ["claude"],
                    "skills": ["sql-query"],
                    "dry_run": True,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res["dry_run"])
                self.assertEqual(res["actionable_count"], 1)
                self.assertEqual(res["results"][0]["action"], "copy_skill")
                self.assertEqual(res["results"][0]["skill"], "sql-query")
        finally:
            server.shutdown()
            server.server_close()

        # CLI status, doctor & global-audit smoke test (capture stdout to keep test log clean)
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main(["status", "--json"], base_dir=self.cfg_dir), 0)
            self.assertEqual(cli_main(["doctor", "--json"], base_dir=self.cfg_dir), 0)
            self.assertEqual(cli_main(["global-audit", "--json"], base_dir=self.cfg_dir), 0)

    def test_09_global_audit_pull_to_global_and_batch_delete(self) -> None:
        audit = get_global_audit_payload(self.store)
        s = audit["summary"]
        self.assertEqual(s["total_global_skills"], 2)
        self.assertEqual(s["local_newer_count"], 1)
        self.assertEqual(s["local_same_count"], 1)

        by_norm = {sk["norm"]: sk for sk in audit["skills"]}
        # sql-query has a NEWER worktree copy in app-a-wt1!
        self.assertTrue(by_norm["sql-query"]["has_local_newer"])
        self.assertEqual(by_norm["sql-query"]["local_copies"][0]["workspace"], "app-a-wt1")
        self.assertEqual(by_norm["sql-query"]["local_copies"][0]["relation"], "local_newer")

        # Pull sql-query from app-a-wt1 -> Global AND clean local copy
        pull_res = pull_local_to_global(
            self.store,
            "sql-query",
            "app-a-wt1",
            "codebuddy",
            target_global_tool="codebuddy",
            remove_source=True,
            dry_run=False,
        )
        self.assertTrue(pull_res["ok"])
        self.assertIn("SQL v3 edited in worktree", (self.g_cb / "sql-query" / "SKILL.md").read_text())
        self.assertFalse((self.wt_sibling / ".codebuddy" / "skills" / "sql-query").exists())

        # Batch delete identical dev-knowledge local copy in app-a
        del_res = delete_batch_locations(
            self.store,
            items=[{"skill": "dev-knowledge", "workspace": "app-a", "tool": "codebuddy"}],
            dry_run=False,
        )
        self.assertTrue(del_res["ok"])
        self.assertFalse((self.repo_a / ".codebuddy" / "skills" / "dev-knowledge").exists())

        # Re-audit should now be 100% clean (0 local copies)!
        audit2 = get_global_audit_payload(self.store)
        self.assertEqual(audit2["summary"]["skills_with_local_copies"], 0)
        self.assertEqual(audit2["summary"]["skills_clean"], 2)

        # Rollback pull_res restores both Global v2 and worktree copy!
        rb = BackupManager(self.store).rollback(pull_res["snapshot_id"])
        self.assertTrue(rb["ok"])
        self.assertIn("SQL v2", (self.g_cb / "sql-query" / "SKILL.md").read_text())
        self.assertTrue((self.wt_sibling / ".codebuddy" / "skills" / "sql-query" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
