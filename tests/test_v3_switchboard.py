"""End-to-end tests for Skill Switchboard v3:
- Antigravity `skills.json` discovery & `include_only` toggling
- Central Hub (`~/.skills/` & `~/.skills/repos/<repo>/`) 1-click agent toggles
- Worktree auto-sharing of Main Repo skills + isolated Worktree experimental skills + Graduation
- Escape Hatch #1: `materialize_target` (project-level & global conversion back to real folders)
- Escape Hatch #2: Full Backup Bundle + zero-dependency standalone `restore_here.py` execution
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skill_restore import main as restore_cli_main
from skillmgr.config import ConfigStore
from skillmgr.hub import (
    build_switchboard,
    consolidate_to_hub,
    delete_scope_skill,
    graduate_skill,
    graduate_skills_batch,
    toggle_agent_skill,
)
from skillmgr.restore import (
    create_full_backup_bundle,
    materialize_target,
    restore_from_bundle,
)
from skillmgr.scanner import get_skill_view_payload
from skillmgr.sync import BackupManager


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


def _write_skill(skills_dir: Path, name: str, content: str, mtime: float | None = None) -> Path:
    sdir = skills_dir / name
    sdir.mkdir(parents=True, exist_ok=True)
    md = sdir / "SKILL.md"
    md.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(md, (mtime, mtime))
    return sdir


class SwitchboardV3Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg_dir = self.base / "cfg"
        self.home = self.base / "home"
        self.hub = self.home / ".skills"
        self.code = self.base / "code"
        for d in (self.cfg_dir, self.home, self.code):
            d.mkdir()

        self.g_cb = self.home / ".codebuddy" / "skills"
        self.g_cl = self.home / ".claude" / "skills"
        self.g_gm = self.home / ".gemini" / "config" / "skills"
        self.g_gm_json = self.home / ".gemini" / "config" / "skills.json"
        self.g_cb.mkdir(parents=True)
        self.g_cl.mkdir(parents=True)
        self.g_gm.mkdir(parents=True)

        # Simulate a typical mixed setup: Claude has `team-db-query`, AGY mounts `~/.claude/skills` via skills.json!
        now = time.time()
        _write_skill(self.g_cl, "team-db-query", "---\ndescription: Team SQL\n---\n# DB Query\n", mtime=now - 30)
        _write_skill(self.g_cb, "wiki-sync", "---\ndescription: Sync wiki\n---\n# Wiki\n", mtime=now - 40)
        _write_skill(self.g_gm, "weekly-report", "---\ndescription: Weekly git report\n---\n# Weekly\n", mtime=now - 50)
        self.g_gm_json.write_text(
            json.dumps({"entries": [{"path": str(self.g_cl.resolve())}]}, indent=2),
            encoding="utf-8",
        )

        # Create repo `svc` with 2 worktrees (`svc-wt1`, `svc.worktrees/exp`)
        self.repo = self.code / "svc"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / ".gitignore").write_text(".codebuddy\n.claude\n.agents\n", encoding="utf-8")
        (self.repo / "main.go").write_text("package main\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

        self.wt1 = self.code / "svc-wt1"
        _git(self.repo, "worktree", "add", "-b", "feat/a", str(self.wt1))
        (self.code / "svc.worktrees").mkdir()
        self.wt2 = self.code / "svc.worktrees" / "exp"
        _git(self.repo, "worktree", "add", "-b", "feat/exp", str(self.wt2))

        # Main repo has shared skill `api-create`; wt2 has experimental skill `auto-develop`!
        _write_skill(self.repo / ".codebuddy" / "skills", "api-create", "# API Create Shared\n", mtime=now - 20)
        _write_skill(self.wt2 / ".codebuddy" / "skills", "auto-develop", "# Experimental Auto Develop\n", mtime=now - 10)

        self.store = ConfigStore(self.cfg_dir)
        cfg = self.store.load()
        cfg["hub_dir"] = str(self.hub)
        cfg["scan_roots"] = [str(self.code)]
        cfg["tools"]["codebuddy"]["global_dir"] = str(self.g_cb)
        cfg["tools"]["claude"]["global_dir"] = str(self.g_cl)
        cfg["tools"]["gemini"]["global_dir"] = str(self.g_gm)
        cfg["tools"]["gemini"]["global_manifest"] = str(self.g_gm_json)
        self.store.save(cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_skills_json_mount_detected_and_3_agents_only(self) -> None:
        sb = build_switchboard(self.store)
        tool_ids = [t["id"] for t in sb["tools"]]
        self.assertEqual(tool_ids, ["codebuddy", "claude", "gemini"])

        g_by_norm = {r["norm"]: r for r in sb["global_scope"]["skills"]}
        # `team-db-query` must show ON in Claude AND ON (via manifest) in Antigravity, OFF in CodeBuddy!
        odq = g_by_norm["team-db-query"]
        self.assertEqual(odq["agents"]["claude"]["state"], "on")
        self.assertEqual(odq["agents"]["gemini"]["state"], "on")
        self.assertEqual(odq["agents"]["gemini"]["via"], "manifest")
        self.assertEqual(odq["agents"]["codebuddy"]["state"], "off")

    def test_02_one_click_toggle_across_all_3_agents_preserves_hub(self) -> None:
        # Turn `wiki-sync` ON for Antigravity -> auto-copies to Hub & mounts via skills.json include_only!
        res = toggle_agent_skill(self.store, "global", "wiki-sync", "gemini", enable=True)
        self.assertTrue(res["ok"])
        self.assertTrue((self.hub / "global" / "wiki-sync" / "SKILL.md").is_file())
        mf = json.loads(self.g_gm_json.read_text())
        hub_entry = next(e for e in mf["entries"] if Path(e["path"]).resolve() == (self.hub / "global").resolve())
        self.assertIn("wiki-sync", hub_entry["include_only"])

        # Disable `wiki-sync` on BOTH CodeBuddy and Antigravity -> still safely stored & viewable in Hub!
        toggle_agent_skill(self.store, "global", "wiki-sync", "codebuddy", enable=False)
        toggle_agent_skill(self.store, "global", "wiki-sync", "gemini", enable=False)
        self.assertFalse((self.g_cb / "wiki-sync").exists())
        self.assertTrue((self.hub / "global" / "wiki-sync" / "SKILL.md").is_file())

        # Viewer still reads it from Hub even with all 3 agents OFF!
        view = get_skill_view_payload(self.store, "wiki-sync")
        self.assertNotIn("error", view)
        self.assertIn("# Wiki", view["files"][0]["content"])

    def test_03_consolidate_shares_worktrees_and_keeps_experimental_isolated(self) -> None:
        # Add an identical physical copy of `api-create` in wt1 first (regression test for file vs dir mtime!)
        _write_skill(self.wt1 / ".codebuddy" / "skills", "api-create", "# API Create Shared\n")

        res = consolidate_to_hub(self.store, scope="all", dry_run=False)
        self.assertTrue(res["ok"])
        self.assertTrue(Path(res["restore_script"]).is_file())

        # Re-running dry-run MUST now report 0 actionable items (button greys out!)
        recheck = consolidate_to_hub(self.store, scope="all", dry_run=True)
        self.assertEqual(recheck["actionable_count"], 0)
        sb_after = build_switchboard(self.store)
        self.assertEqual(sb_after["pending_consolidate_count"], 0)
        # Legacy ~/.claude/skills entry in skills.json was pruned cleanly
        mf = json.loads(self.g_gm_json.read_text())
        self.assertEqual(len(mf["entries"]), 1)
        self.assertEqual(Path(mf["entries"][0]["path"]).resolve(), (self.hub / "global").resolve())

        # Shared skill `api-create` is now in `~/.skills/repos/svc/api-create` and symlinked in main + wt1 + wt2!
        for ws_dir in (self.repo, self.wt1, self.wt2):
            p = ws_dir / ".codebuddy" / "skills" / "api-create"
            self.assertTrue(p.is_symlink(), f"Expected symlink at {p}")
            self.assertIn("API Create Shared", (p / "SKILL.md").read_text())

        # Git status in `svc` MUST remain 100% clean (no untracked .skills folder inside repo)!
        st = subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertEqual(st.strip(), "")

        # Experimental skill `auto-develop` in wt2 stayed a local non-symlink folder ONLY in wt2!
        exp_p = self.wt2 / ".codebuddy" / "skills" / "auto-develop"
        self.assertTrue(exp_p.is_dir() and not exp_p.is_symlink())
        self.assertFalse((self.repo / ".codebuddy" / "skills" / "auto-develop").exists())
        self.assertFalse((self.wt1 / ".codebuddy" / "skills" / "auto-develop").exists())

        # Now batch graduate experimental skills (`auto-develop` + `exp-two`) from wt2 -> Repo Shared (`svc`):
        _write_skill(self.wt2 / ".codebuddy" / "skills", "exp-two", "# Experimental Two\n")
        grad = graduate_skills_batch(
            self.store,
            items=[
                {"skill": "auto-develop", "source_ws": "svc/exp"},
                {"skill": "exp-two", "source_ws": "svc/exp"},
            ],
            target_scope="svc",
        )
        self.assertTrue(grad["ok"])
        self.assertEqual(grad["count"], 2)
        for ws_dir in (self.repo, self.wt1, self.wt2):
            for sname in ("auto-develop", "exp-two"):
                p = ws_dir / ".codebuddy" / "skills" / sname
                self.assertTrue(p.is_symlink())

    def test_04_escape_hatches_materialize_and_standalone_restore_script(self) -> None:
        # 1. Consolidate everything first (which creates pre-consolidate full backup bundle)
        consolidate_res = consolidate_to_hub(self.store, scope="all", dry_run=False)
        restore_py = consolidate_res["restore_script"]

        # Verify symlinks exist before materialize
        self.assertTrue((self.repo / ".codebuddy" / "skills" / "api-create").is_symlink())
        self.assertTrue((self.g_cb / "wiki-sync").is_symlink())

        # 2. Escape Hatch #1: Project-level `materialize` on `svc` ONLY!
        mat_svc = materialize_target(self.store, target="svc", dry_run=False)
        self.assertTrue(mat_svc["ok"])
        self.assertGreaterEqual(mat_svc["actionable_count"], 3)
        for ws_dir in (self.repo, self.wt1, self.wt2):
            p = ws_dir / ".codebuddy" / "skills" / "api-create"
            self.assertTrue(p.is_dir() and not p.is_symlink())
            self.assertIn("API Create Shared", (p / "SKILL.md").read_text())
        # Global was untouched by project-level materialize!
        self.assertTrue((self.g_cb / "wiki-sync").is_symlink())

        # Materialize `global` too (detaches Global symlinks AND materializes skills.json mounts into real folders!)
        mat_g = materialize_target(self.store, target="global", dry_run=False)
        self.assertTrue(mat_g["ok"])
        self.assertTrue((self.g_cb / "wiki-sync").is_dir() and not (self.g_cb / "wiki-sync").is_symlink())
        self.assertTrue((self.g_gm / "team-db-query" / "SKILL.md").is_file())
        self.assertFalse(self.g_gm_json.exists())

        # 3. Escape Hatch #2: Execute standalone zero-dependency `restore_here.py` via subprocess!
        # Mess up `svc` by deleting its `.codebuddy/skills`, then run standalone `restore_here.py --target svc --apply`
        import shutil
        shutil.rmtree(self.repo / ".codebuddy")
        shutil.rmtree(self.wt1 / ".codebuddy")
        out = subprocess.run(
            [sys.executable, restore_py, "--target", "svc", "--apply"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("[APPLIED]", out.stdout)
        # Original pre-consolidate `svc` state restored: main has `api-create` real dir, wt1 had none!
        self.assertTrue((self.repo / ".codebuddy" / "skills" / "api-create" / "SKILL.md").is_file())
        self.assertFalse((self.wt1 / ".codebuddy" / "skills" / "api-create").exists())

        # Also smoke test `skill_restore.py list` CLI
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(restore_cli_main(["list", "--json"], base_dir=self.cfg_dir), 0)

    def test_05_consolidate_converges_worktree_cross_links_and_mtime_jitter(self) -> None:
        # Simulate pre-existing worktree physical copies & cross-tool relative symlinks (`.claude -> ../../.codebuddy`)
        # with newer file mtime than hub folder mtime, PLUS a dual-entry skills.json (legacy + hub).
        _write_skill(self.repo / ".claude" / "skills", "api-create", "# API Create Shared\nGenerates Gin endpoints.\n")
        _write_skill(self.wt1 / ".codebuddy" / "skills", "api-create", "# API Create Shared\nGenerates Gin endpoints.\n")
        wt1_cl = self.wt1 / ".claude" / "skills" / "api-create"
        wt1_cl.parent.mkdir(parents=True, exist_ok=True)
        wt1_cl.symlink_to("../../.codebuddy/skills/api-create")

        # Bump wt1 file mtime slightly ahead (identical MD5!) to ensure mtime jitter never prevents convergence
        import os, time
        now = time.time() + 100
        os.utime(self.wt1 / ".codebuddy" / "skills" / "api-create" / "SKILL.md", (now, now))

        plan_before = consolidate_to_hub(self.store, scope="all", dry_run=True)
        self.assertGreater(plan_before["actionable_count"], 0)

        # Main's CodeBuddy copy ("# API Create Shared\n") differs from the Claude / wt1 copies, so the
        # plan must ask instead of picking by mtime. Identical copies with jittered mtimes are one variant.
        conflict = next(op for op in plan_before["results"] if op["action"] == "conflict")
        self.assertEqual((conflict["scope"], conflict["skill"]), ("svc", "api-create"))
        self.assertEqual(len(conflict["variants"]), 2)
        longer = next(v for v in conflict["variants"] if "svc:claude" in v["locations"])
        self.assertIn("svc-wt1:codebuddy", longer["locations"])

        # Applying without a choice leaves the conflicted skill alone.
        skipped = consolidate_to_hub(self.store, scope="svc", dry_run=False)
        self.assertEqual(skipped["skipped_count"], 1)
        self.assertEqual(
            (self.repo / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text(), "# API Create Shared\n"
        )
        self.assertFalse((self.repo / ".codebuddy" / "skills" / "api-create").is_symlink())

        exec_res = consolidate_to_hub(
            self.store, scope="all", dry_run=False, choices={conflict["choice_key"]: longer["path"]}
        )
        self.assertTrue(exec_res["ok"])
        self.assertIn(
            "Generates Gin endpoints.",
            (self.repo / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text(),
        )

        # Immediately after consolidate, pending count MUST be 0, even after subsequent toggles!
        self.assertEqual(consolidate_to_hub(self.store, scope="all", dry_run=True)["actionable_count"], 0)
        self.assertEqual(build_switchboard(self.store)["pending_consolidate_count"], 0)

        # Toggle skills ON and OFF on global gemini & claude -> pending count MUST stay 0!
        toggle_agent_skill(self.store, scope="global", skill_norm="wiki-sync", tool_id="gemini", enable=True)
        toggle_agent_skill(self.store, scope="global", skill_norm="team-db-query", tool_id="gemini", enable=False)
        self.assertEqual(build_switchboard(self.store)["pending_consolidate_count"], 0)
        self.assertEqual(consolidate_to_hub(self.store, scope="all", dry_run=True)["actionable_count"], 0)

    def _add_repo(self, path: Path, skill: str, content: str) -> None:
        path.mkdir(parents=True)
        _git(path, "init", "-b", "main")
        (path / "README").write_text("x\n", encoding="utf-8")
        _git(path, "add", ".")
        _git(path, "commit", "-m", "init")
        _write_skill(path / ".codebuddy" / "skills", skill, content)

    def _set_cfg(self, **kw: object) -> None:
        cfg = self.store.load()
        cfg.update(kw)
        self.store.save(cfg)

    def test_06_same_named_repos_get_separate_hub_folders(self) -> None:
        work = self.base / "work"
        self._add_repo(work / "svc", "api-create", "# Other team's api-create\n")
        self._set_cfg(scan_roots=[str(self.code), str(work)])

        sb = build_switchboard(self.store)
        scopes = {r["id"]: r for r in sb["repo_scopes"]}
        self.assertIn("svc", scopes)
        self.assertIn("svc-2", scopes)
        # The repo found first (first scan root) keeps the plain name.
        self.assertEqual(Path(scopes["svc"]["main_path"]).resolve(), self.repo.resolve())
        self.assertEqual(Path(scopes["svc-2"]["main_path"]).resolve(), (work / "svc").resolve())

        self.assertTrue(toggle_agent_skill(self.store, "svc", "api-create", "claude", enable=True)["ok"])
        self.assertTrue(toggle_agent_skill(self.store, "svc-2", "api-create", "claude", enable=True)["ok"])
        self.assertEqual((self.hub / "repos" / "svc" / "api-create" / "SKILL.md").read_text(), "# API Create Shared\n")
        self.assertEqual(
            (self.hub / "repos" / "svc-2" / "api-create" / "SKILL.md").read_text(), "# Other team's api-create\n"
        )

    def test_07_nested_repos_found_up_to_scan_depth(self) -> None:
        nested = self.code / "org" / "team" / "deep-svc"
        self._add_repo(nested, "deep-skill", "# Deep\n")

        self._set_cfg(scan_depth=1)
        self.assertNotIn("deep-svc", {r["id"] for r in build_switchboard(self.store)["repo_scopes"]})

        self._set_cfg(scan_depth=3)
        scopes = {r["id"]: r for r in build_switchboard(self.store)["repo_scopes"]}
        self.assertIn("deep-svc", scopes)
        self.assertIn("svc", scopes)  # top-level repo unaffected
        # A repo's own subfolders are not walked into as separate workspaces.
        self.assertNotIn("skills", scopes)

    def test_08_toggle_asks_when_copies_differ(self) -> None:
        # No Hub copy yet, and Global CodeBuddy and Claude hold different content for `wiki-sync`:
        # enabling it for Antigravity must not pick one by mtime.
        _write_skill(self.g_cl, "wiki-sync", "---\ndescription: Sync wiki\n---\n# Wiki (Claude edit)\n", mtime=time.time() + 500)
        res = toggle_agent_skill(self.store, "global", "wiki-sync", "gemini", enable=True)
        self.assertIn("conflict", res)
        self.assertFalse((self.hub / "global" / "wiki-sync").exists())
        variants = res["conflict"]["variants"]
        self.assertEqual(len(variants), 2)

        # Choosing the older CodeBuddy copy wins even though Claude's mtime is newer.
        cb = next(v for v in variants if "global:codebuddy" in v["locations"])
        res = toggle_agent_skill(self.store, "global", "wiki-sync", "gemini", enable=True, source_path=cb["path"])
        self.assertTrue(res["ok"])
        self.assertIn("# Wiki\n", (self.hub / "global" / "wiki-sync" / "SKILL.md").read_text())

        # Now the Hub holds the CodeBuddy version; switching Claude on would replace its differing copy -> ask.
        res = toggle_agent_skill(self.store, "global", "wiki-sync", "claude", enable=True)
        self.assertIn("conflict", res)
        self.assertFalse((self.g_cl / "wiki-sync").is_symlink())
        self.assertIn("Claude edit", (self.g_cl / "wiki-sync" / "SKILL.md").read_text())

        # A path that is not one of the variants is not accepted as a choice.
        res = toggle_agent_skill(self.store, "global", "wiki-sync", "claude", enable=True, source_path="/etc")
        self.assertIn("conflict", res)

        # Enabling an agent whose slot is empty just links it to the Hub copy, no question asked.
        import shutil
        shutil.rmtree(self.g_cl / "wiki-sync")
        self.assertTrue(toggle_agent_skill(self.store, "global", "wiki-sync", "claude", enable=True)["ok"])
        self.assertTrue((self.g_cl / "wiki-sync").is_symlink())

    # ── Data safety: nothing the tool replaces or removes may become unrecoverable ──

    def _add_repo_with_own_api_create(self) -> Path:
        """Second repo whose `api-create` is a different skill that merely shares the name."""
        other = self.code / "other"
        other.mkdir()
        _git(other, "init", "-b", "main")
        (other / ".gitignore").write_text(".codebuddy\n.claude\n.agents\n", encoding="utf-8")
        _git(other, "add", ".")
        _git(other, "commit", "-m", "init")
        _write_skill(other / ".codebuddy" / "skills", "api-create", "# Other repo's own version\n")
        return other / ".codebuddy" / "skills" / "api-create"

    def _assert_promotion_spared_other_repo(self, res: dict, other_link: Path) -> None:
        self.assertTrue(res["ok"])
        self.assertIn("Shared", (self.hub / "global" / "api-create" / "SKILL.md").read_text())
        # svc's identical copies are gone, the other repo's skill still works and is reported.
        self.assertFalse(os.path.lexists(self.repo / ".codebuddy" / "skills" / "api-create"))
        self.assertFalse((self.hub / "repos" / "svc" / "api-create").exists())
        self.assertIn("own version", (other_link / "SKILL.md").read_text())
        self.assertTrue(any("other:codebuddy" in k for k in res["kept_copies"]))
        # Rollback brings back svc's Hub copy as well, so its links work again.
        BackupManager(self.store).rollback(res["snapshot_id"])
        self.assertIn("Shared", (self.repo / ".codebuddy" / "skills" / "api-create" / "SKILL.md").read_text())

    def test_09_promote_to_global_keeps_other_repos_different_skill(self) -> None:
        other_link = self._add_repo_with_own_api_create()
        consolidate_to_hub(self.store, scope="all", dry_run=False)
        res = graduate_skill(self.store, "api-create", "svc", "global")
        self._assert_promotion_spared_other_repo(res, other_link)

    def test_10_batch_promote_keeps_other_repos_different_skill(self) -> None:
        other_link = self._add_repo_with_own_api_create()
        consolidate_to_hub(self.store, scope="all", dry_run=False)
        res = graduate_skills_batch(self.store, [{"skill": "api-create", "source_ws": "svc"}], "global")
        self._assert_promotion_spared_other_repo(res, other_link)

    def test_11_graduate_backs_up_old_spelling_it_replaces(self) -> None:
        old = _write_skill(self.wt1 / ".codebuddy" / "skills", "auto_develop", "# wt1 old spelling\n")
        wt2_id = next(
            e["workspace"] for r in build_switchboard(self.store)["repo_scopes"]
            for e in r["experimental_skills"] if "Experimental" in e["description"]
        )
        res = graduate_skill(self.store, "auto-develop", wt2_id, "svc", clean_local=False)
        self.assertFalse(old.exists())
        BackupManager(self.store).rollback(res["snapshot_id"])
        self.assertIn("wt1 old spelling", (old / "SKILL.md").read_text())

    def test_12_bundle_restores_skills_after_hub_is_lost(self) -> None:
        consolidate_to_hub(self.store, scope="all", dry_run=False)
        bundle = create_full_backup_bundle(self.store, label="linked")
        shutil.rmtree(self.hub)
        shutil.rmtree(self.g_cb)
        subprocess.run([sys.executable, bundle["restore_script"], "--target", "global", "--apply"], check=True, capture_output=True)
        self.assertIn("# Wiki", (self.g_cb / "wiki-sync" / "SKILL.md").read_text())
        self.assertFalse((self.hub / "repos").exists())

        # Restoring one worktree also brings back the repo's missing Hub skills its links need.
        link = self.repo / ".codebuddy" / "skills" / "api-create"
        self.assertFalse(link.exists())
        wt1_id = next(w["id"] for r in build_switchboard(self.store)["repo_scopes"] for w in r["worktrees"] if w["path"].endswith("svc-wt1"))
        self.assertTrue(restore_from_bundle(self.store, bundle["id"], target=wt1_id, dry_run=False)["ok"])
        self.assertTrue((link / "SKILL.md").is_file())

    def test_13_restore_keeps_what_it_replaces(self) -> None:
        consolidate_to_hub(self.store, scope="all", dry_run=False)
        bundle = create_full_backup_bundle(self.store, label="old")
        wiki = self.hub / "global" / "wiki-sync" / "SKILL.md"
        wiki.write_text("# Wiki edited after backup\n", encoding="utf-8")
        _write_skill(self.hub / "global", "added-later", "# Added later\n")

        res = restore_from_bundle(self.store, bundle["id"], target="global", dry_run=False)
        self.assertNotIn("edited", wiki.read_text())
        self.assertTrue((self.hub / "global" / "added-later" / "SKILL.md").is_file())
        BackupManager(self.store).rollback(res["snapshot_id"])
        self.assertIn("edited", wiki.read_text())

        subprocess.run([sys.executable, bundle["restore_script"], "--target", "global", "--apply"], check=True, capture_output=True)
        self.assertNotIn("edited", wiki.read_text())
        kept = [p.read_text() for p in Path(bundle["bundle_dir"]).glob("replaced_*/*_wiki-sync/SKILL.md")]
        self.assertEqual(kept, ["# Wiki edited after backup\n"])

    def test_14_consolidate_can_undo_replacing_the_hub_copy(self) -> None:
        hub_md = _write_skill(self.hub / "global", "wiki-sync", "# Old hub content\n") / "SKILL.md"
        plan = consolidate_to_hub(self.store, scope="global", dry_run=True)
        op = next(o for o in plan["results"] if o["action"] == "conflict")
        local = next(v["path"] for v in op["variants"] if "hub" not in v["locations"])
        res = consolidate_to_hub(self.store, scope="global", dry_run=False, choices={op["choice_key"]: local})
        self.assertNotIn("Old hub", hub_md.read_text())
        restore_from_bundle(self.store, res["backup_bundle_id"], target="global", dry_run=False)
        self.assertIn("Old hub", hub_md.read_text())

    def test_15_dotfiles_are_part_of_a_skill(self) -> None:
        env = self.g_cb / "wiki-sync" / ".env"
        env.write_text("A=1\n", encoding="utf-8")
        (self.g_cb / "wiki-sync" / ".git").mkdir()
        (self.g_cb / "wiki-sync" / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")
        res = consolidate_to_hub(self.store, scope="global", dry_run=False)
        self.assertEqual((self.hub / "global" / "wiki-sync" / ".env").read_text(), "A=1\n")
        # Repository history is not copied into the Hub, but the backup still has it.
        self.assertFalse((self.hub / "global" / "wiki-sync" / ".git").exists())
        self.assertTrue(list((self.cfg_dir / ".backups" / res["backup_bundle_id"]).glob("payload/*/wiki-sync/.git/HEAD")))

        # Copies that differ only in a dotfile are different versions.
        shutil.copytree(self.hub / "global" / "wiki-sync", self.g_cl / "wiki-sync")
        (self.g_cl / "wiki-sync" / ".env").write_text("A=2\n", encoding="utf-8")
        self.assertIn("conflict", toggle_agent_skill(self.store, "global", "wiki-sync", "claude", enable=True))

    def test_16_bundles_and_snapshots_have_separate_quotas(self) -> None:
        cfg = self.store.load()
        cfg["max_backups"] = 2
        self.store.save(cfg)
        for _ in range(3):
            create_full_backup_bundle(self.store)
        for _ in range(3):
            snap = BackupManager(self.store).create_snapshot("s", [self.g_cb / "wiki-sync"])
        names = [d.name for d in (self.cfg_dir / ".backups").iterdir()]
        self.assertEqual(sum(n.startswith("bundle_") for n in names), 2)
        self.assertEqual(sum(not n.startswith("bundle_") for n in names), 2)
        self.assertEqual(snap["item_count"], 1)

    def test_17_failed_copy_leaves_the_old_hub_skill_alone(self) -> None:
        hub_md = _write_skill(self.hub / "global", "wiki-sync", "# Old hub content\n") / "SKILL.md"
        (self.g_cb / "wiki-sync" / "dangling").symlink_to(self.base / "nowhere")
        with self.assertRaises(OSError):
            toggle_agent_skill(
                self.store, "global", "wiki-sync", "codebuddy", enable=True,
                source_path=str((self.g_cb / "wiki-sync").resolve()),
            )
        self.assertIn("Old hub", hub_md.read_text())
        self.assertEqual([p.name for p in (self.hub / "global").iterdir()], ["wiki-sync"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
