# Skill Switchboard

A **local hub and switchboard** for AI coding-agent skills. Keep exactly one copy of each skill, and switch it on per agent (Claude Code, CodeBuddy, Antigravity, …), per repository and per git worktree.

Pure Python 3 standard library (3.9+), zero third-party dependencies. Local web UI + CLI.

## Why

A skill (`SKILL.md` + scripts + references) is just a directory, but every agent looks for it in its own place:

| Agent | Global location | Project location |
|---|---|---|
| Claude Code | `~/.claude/skills/` | `<repo>/.claude/skills/` |
| CodeBuddy | `~/.codebuddy/skills/` | `<repo>/.codebuddy/skills/` |
| Antigravity | mounted via `~/.gemini/config/skills.json` | `<repo>/.agents/skills/` |

So one skill quickly turns into a pile of copies: **repositories × worktrees × agents**. Three repos with two worktrees each, used from three agents, can leave you with 18 copies of a single `code-review`. That leads to:

- **Drift**: you improve a skill in one worktree, every other copy stays stale, and a few weeks later nobody knows which one is newest.
- **Name splits**: `api_create` here, `api-create` there, and the agent treats them as two different skills.
- **Lost experiments**: a new skill tried out in a feature worktree disappears with the worktree, and sharing it with other repos means copying by hand.
- **Mixed mechanisms**: Antigravity mounts skills through `skills.json`, the others use directories, and each is managed separately.

```text
Before: the same skill scattered around, every copy slightly different

~/.claude/skills/code-review/                                  ← March version
~/.codebuddy/skills/code_review/                               ← May version, different name
~/code/app-a/.codebuddy/skills/code-review/                    ← July version
~/code/app-a/.claude/skills/code-review/                       ← July version (copied)
~/code/app-a.worktrees/feat-x/.codebuddy/skills/code-review/   ← edited in August, newest
~/code/app-b/.codebuddy/skills/code_review/                    ← May version
...
```

## The idea: one real copy, mounted where needed

1. **Store each skill once.** The real files live in a central hub, `~/.skills/`: shared skills under `global/`, repo-specific ones under `repos/<repo>/`.
2. **Agent directories only hold switches.** Enabling a skill for an agent creates a symlink in that agent's directory pointing at the hub (for Antigravity, an `include_only` entry in `skills.json`). Disabling removes the link; the real copy is untouched.
3. **Worktrees share by default; experiments stay local.** A repo's main checkout and all of its worktrees link to the same hub copy. A real directory created directly inside one worktree is treated as an *experimental skill*, which you can promote to the repo's shared set or to global with one click.
4. **You can always go back to plain folders.** `materialize` replaces links in place with real directories holding the latest content. Before every bulk reorganization a full backup bundle is created, including a standalone `restore_here.py` that does not depend on this project. Uninstalling the tool never leaves you with dangling links.

## Layout

```text
~/.skills/                              hub: the single real copy of every skill
├── global/
│   ├── code-review/                    SKILL.md, scripts/, references/ ...
│   └── db-guide/
└── repos/
    └── app-a/
        └── api-create/                 skill that belongs to app-a only

~/.claude/skills/
│   └── code-review  ───────→  ~/.skills/global/code-review
~/.codebuddy/skills/
│   ├── code-review  ───────→  ~/.skills/global/code-review
│   └── db-guide     ───────→  ~/.skills/global/db-guide
~/.gemini/config/skills.json            Antigravity: no link, a mount entry (absolute path)
                                        { "path": "/Users/you/.skills/global",
                                          "include_only": ["code-review"] }

~/code/app-a/                           main checkout
└── .codebuddy/skills/
    └── api-create   ───────→  ~/.skills/repos/app-a/api-create
~/code/app-a.worktrees/feat-x/          a worktree of the same repo
└── .codebuddy/skills/
    ├── api-create   ───────→  ~/.skills/repos/app-a/api-create   (shared with main)
    └── new-idea/                       real directory = experimental skill
```

The same relationships as a graph:

```mermaid
flowchart LR
    subgraph HUB["~/.skills (real copies)"]
        G1["global/code-review"]
        G2["global/db-guide"]
        R1["repos/app-a/api-create"]
    end
    subgraph GLOBAL["Global agent directories"]
        CL["~/.claude/skills"]
        CB["~/.codebuddy/skills"]
        AG["~/.gemini/config/skills.json"]
    end
    subgraph REPO["Repository app-a"]
        MAIN["main checkout .codebuddy/skills"]
        WT["worktree feat-x .codebuddy/skills"]
        EXP["new-idea (experimental, real dir)"]
    end
    CL -- symlink --> G1
    CB -- symlink --> G1
    CB -- symlink --> G2
    AG -. include_only .-> G1
    MAIN -- symlink --> R1
    WT -- symlink --> R1
    WT --- EXP
    EXP -. promote .-> HUB
```

Two exceptions:

- **The team repo already tracks `.codebuddy/skills/` (or similar) in git.** Then no symlink is created; the hub content is copied in as real files, so you never commit links that point into your own home directory.
- **Your agent is not in the default list.** Add it in Settings with its global and project skill directories, e.g. `~/.cursor/skills` and `.cursor/skills` for Cursor.

## The UI

The main view has just two levels: `🌍 Global` and one tab per `📁 repository`. Each skill is a row with one switch per agent (`✓ Enabled` / `+ Enable` / `↻ Update`). Also:

- **Consolidate to Hub**: finds existing scattered copies, moves the most recently modified one into the hub, and replaces the others with links (dry-run preview first, automatic snapshot before applying).
- **🧪 Worktree Experimental Skills**: local skills found in worktrees, promotable to the repo or to global.
- **Detach / Restore**: `materialize` and restoring from backup bundles.
- Maintenance tools: diff between copies, name normalization, broken-link cleanup, and more.

The UI is available in English and Chinese.

## Quick start

With [uv](https://docs.astral.sh/uv/), run it without installing anything first:

```bash
uvx --from git+https://github.com/wenzhiTeo/skill-switchboard skill-switchboard
```

This opens the web UI at http://127.0.0.1:8666. To keep the command around, install it with either tool:

```bash
uv tool install git+https://github.com/wenzhiTeo/skill-switchboard
pipx install git+https://github.com/wenzhiTeo/skill-switchboard
```

Then run `skill-switchboard`, and update with `uv tool upgrade skill-switchboard` or `pipx upgrade skill-switchboard`.

Or run it from a checkout, with nothing but Python:

```bash
git clone https://github.com/wenzhiTeo/skill-switchboard.git
cd skill-switchboard
python3 skill_manager.py
```

On first run, open Settings and add the folders where you keep your repositories as scan roots (`~/code`, `~/projects`, `~/src` and a few other common locations are picked up automatically if they exist). Your settings and backups are saved in `~/.skill-switchboard/`, however you run it, so upgrading or uninstalling does not touch them.

Older versions kept both inside the checkout. The first time you run `skill_manager.py` or `skill_restore.py` from that checkout, they are copied to `~/.skill-switchboard/`; the originals stay where they are.

## Fallback and restore

These commands are for a checkout. If you installed the tool, use `skill-switchboard-restore` instead of `python3 skill_restore.py`.

```bash
# Turn links back into real directories for one repo (and its worktrees), global, or everything.
# Dry-run by default; add --apply to execute.
python3 skill_restore.py materialize --target my-app
python3 skill_restore.py materialize --target my-app --apply
python3 skill_restore.py materialize --target all --apply

# Create a full backup bundle / list bundles / restore one repo from a bundle
python3 skill_restore.py backup --label before-cleanup
python3 skill_restore.py list
python3 skill_restore.py restore <bundle_id> --target my-app --apply
```

The `restore_here.py` inside each bundle runs on its own, even after this project has been deleted.

## Security

The API behind the web UI moves and deletes local files, so:

- it listens on `127.0.0.1` by default;
- it only accepts requests whose Host / Origin point at itself, and POST bodies must be `application/json`, so other web pages open in your browser cannot drive it (CSRF, DNS rebinding);
- skill and repository names may not contain path separators or `..`.

Exposing it to your network with `--host 0.0.0.0` is not recommended.

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
