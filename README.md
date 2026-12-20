# Skill Switchboard

给 AI 编程 Agent 的 Skill 做一个**本地中心库 + 开关台**：每个 Skill 只存一份，按需挂到 Claude Code、CodeBuddy、Antigravity 等不同 Agent，以及不同仓库和 git worktree 里。

纯 Python 3 标准库（3.9+），零第三方依赖；本地 Web UI + CLI。

## 为什么需要它

Skill（`SKILL.md` + 脚本 + 参考资料）本质上是一个目录，各家 Agent 都只认自己的位置：

| Agent | 全局目录 | 项目目录 |
|---|---|---|
| Claude Code | `~/.claude/skills/` | `<repo>/.claude/skills/` |
| CodeBuddy | `~/.codebuddy/skills/` | `<repo>/.codebuddy/skills/` |
| Antigravity | `~/.gemini/config/skills.json` 挂载 | `<repo>/.agents/skills/` |

于是同一个 Skill 很快会变成一堆副本：**仓库数 × worktree 数 × Agent 数**。3 个仓库、每个 2 个 worktree、用 3 个 Agent，一个 `code-review` 就可能有 18 份。随之而来的是：

- **版本漂移**：在某个 worktree 里改好了，其他副本还是旧的；过几周已经分不清哪份最新。
- **命名分裂**：有的叫 `api_create`，有的叫 `api-create`，Agent 当成两个 Skill。
- **试验难收口**：在 feature worktree 里试了个新 Skill，删 worktree 时一起丢了；想推广到其他仓库只能手动复制。
- **机制不统一**：Antigravity 用 `skills.json` 挂载，其他用目录，各管各的。

```text
整理前：同一个 skill 散落在各处，内容各不相同

~/.claude/skills/code-review/              ← 3 月版
~/.codebuddy/skills/code_review/           ← 5 月版，命名还不一样
~/code/app-a/.codebuddy/skills/code-review/            ← 7 月版
~/code/app-a/.claude/skills/code-review/               ← 7 月版（复制过来的）
~/code/app-a.worktrees/feat-x/.codebuddy/skills/code-review/   ← 8 月改过，最新
~/code/app-b/.codebuddy/skills/code_review/            ← 5 月版
...
```

## 思路：一份真身，按需挂载

1. **真身只存一处**：所有 Skill 的实体文件放进中心库 `~/.skills/`。全局的在 `global/`，只属于某个仓库的在 `repos/<repo>/`。
2. **Agent 目录里只放"开关"**：给某个 Agent 启用一个 Skill，就是在它的目录里建一个指向中心库的软链（Antigravity 则写进 `skills.json` 的 `include_only`）。关掉就是删掉这个软链，真身不受影响。
3. **worktree 默认共享，试验单独放**：同一仓库的主目录和所有 worktree 都链到同一份真身；在某个 worktree 里直接新建的实体目录被识别为"试验性 Skill"，可以一键转正为本仓共享，或升为全局。
4. **随时可以退回普通文件夹**：`materialize` 把软链原地换成带最新内容的实体目录；每次批量整理前自动打一个完整备份包，包里自带一个不依赖本项目的 `restore_here.py`。不想用了，工具删掉也不会留下一地断链。

## 目录结构

```text
~/.skills/                                   中心库：每个 Skill 的唯一真身
├── global/
│   ├── code-review/                         SKILL.md、scripts/、references/ ...
│   └── db-guide/
└── repos/
    └── app-a/
        └── api-create/                      只属于 app-a 的 Skill

~/.claude/skills/
│   └── code-review  ─────────────────────→  ~/.skills/global/code-review
~/.codebuddy/skills/
│   ├── code-review  ─────────────────────→  ~/.skills/global/code-review
│   └── db-guide     ─────────────────────→  ~/.skills/global/db-guide
~/.gemini/config/skills.json                 Antigravity 不建链，写挂载项（绝对路径）：
                                             { "path": "/Users/you/.skills/global",
                                               "include_only": ["code-review"] }

~/code/app-a/                                主仓库
└── .codebuddy/skills/
    └── api-create   ─────────────────────→  ~/.skills/repos/app-a/api-create
~/code/app-a.worktrees/feat-x/               同一仓库的 worktree
└── .codebuddy/skills/
    ├── api-create   ─────────────────────→  ~/.skills/repos/app-a/api-create（与主仓共享）
    └── new-idea/                            实体目录 = 试验性 Skill，可转正或升为全局
```

同样的关系换个角度看：

```mermaid
flowchart LR
    subgraph HUB["~/.skills（真身）"]
        G1["global/code-review"]
        G2["global/db-guide"]
        R1["repos/app-a/api-create"]
    end
    subgraph GLOBAL["全局 Agent 目录"]
        CL["~/.claude/skills"]
        CB["~/.codebuddy/skills"]
        AG["~/.gemini/config/skills.json"]
    end
    subgraph REPO["仓库 app-a"]
        MAIN["主目录 .codebuddy/skills"]
        WT["worktree feat-x .codebuddy/skills"]
        EXP["new-idea（试验性，实体目录）"]
    end
    CL -- 软链 --> G1
    CB -- 软链 --> G1
    CB -- 软链 --> G2
    AG -. include_only .-> G1
    MAIN -- 软链 --> R1
    WT -- 软链 --> R1
    WT --- EXP
    EXP -. 转正 / 升为全局 .-> HUB
```

两个例外：

- **团队仓库已经把 `.codebuddy/skills/` 等目录纳入 git 跟踪**：这时不建软链，而是把中心库内容复制成实体文件，避免把指向你本机路径的软链提交给同事。
- **Agent 不在默认列表里**：在 Settings 里添加，填上它的全局目录和项目目录即可，例如 Cursor 的 `~/.cursor/skills` 和 `.cursor/skills`。

## 界面

主界面只有两层：`🌍 Global` 和每个 `📁 仓库`。每个 Skill 一行，每个 Agent 一个开关（`✓ 已启用` / `+ 启用` / `↻ 待更新`）。另外有：

- **Consolidate to Hub**：扫描现有的散落副本，按修改时间取最新的一份收进中心库，再把各处换成软链（先 Dry-Run 预览，执行前自动快照）。
- **🧪 Worktree 试验性 Skill**：列出各 worktree 里的本地 Skill，一键转正或升为全局。
- **Detach / Restore**：`materialize` 和备份包恢复。
- 差异对比、命名规范化、断链清理等维护工具。

## 快速开始

```bash
git clone https://github.com/wenzhiTeo/skill-switchboard.git
cd skill-switchboard
python3 skill_manager.py            # 启动 Web UI：http://127.0.0.1:8666
```

首次打开后，在 Settings 里把你放代码仓库的目录加入扫描路径（默认会自动识别 `~/code`、`~/projects`、`~/src` 等常见位置）。个人设置保存在本目录的 `skill_manager_config.json`，备份在 `.backups/`，两者都已被 `.gitignore` 忽略。

## 兜底与恢复

```bash
# 把某个仓库（含其 worktree）、global 或全部的软链原地换回实体目录（默认 Dry-Run，加 --apply 执行）
python3 skill_restore.py materialize --target my-app
python3 skill_restore.py materialize --target my-app --apply
python3 skill_restore.py materialize --target all --apply

# 手动创建完整备份包 / 查看备份包 / 按仓库恢复
python3 skill_restore.py backup --label before-cleanup
python3 skill_restore.py list
python3 skill_restore.py restore <bundle_id> --target my-app --apply
```

备份包里的 `restore_here.py` 可以单独运行，即使本项目已删除也能恢复。

## 安全说明

Web UI 背后的接口会移动和删除本地文件，因此：

- 默认只监听 `127.0.0.1`；
- 只接受 Host / Origin 指向自身的请求，POST 只接受 `application/json`，防止你在浏览器里打开的其他网页（CSRF、DNS rebinding）调用它；
- Skill 名和仓库名禁止包含路径分隔符和 `..`。

不建议用 `--host 0.0.0.0` 暴露到局域网。

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
