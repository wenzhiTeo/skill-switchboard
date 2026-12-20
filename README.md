# Skill Switchboard (v3)

面向 **CodeBuddy · Claude Code · Antigravity** 三平台的零学习成本 Skill 开关台与中心化管理工具（纯 Python 3 标准库、零第三方依赖）。

## 核心设计

1. **三平台一键开关台（Switchboard）**：
   - 主界面仅聚焦 `🌍 Global` 与各 `📁 项目仓库` 两个层级，每个 Skill 直接呈现 `CodeBuddy` / `Claude Code` / `Antigravity` 三个开关按钮（`✓ 已启用` / `+ 启用` / `↻ 待更新`）。
   - **Antigravity 原生 `skills.json` 零拷贝支持**：自动识别并维护 `~/.gemini/config/skills.json` 的 `entries` 与 `include_only`（使用绝对路径，不重复拷贝脚本与 `.env` 凭证）。
2. **统一中心库（`~/.skills/`）+ 仓库零污染**：
   - Global 技能归档于 `~/.skills/global/<skill>/`；项目级共享技能归档于 `~/.skills/repos/<repo>/<skill>/`（不在业务 Git 仓库根目录新增未忽略文件夹，保持 `git status` 干净；对已纳入 Git 跟踪的团队仓库自动退回实体文件复制）。
3. **Worktree 默认共享主仓 + 支持独立试验性技能**：
   - 同一仓库下的所有 Worktree 通过单技能级软链默认共享主仓已启用技能；
   - 在任意 Worktree 的 `.codebuddy/skills/` 或 `.claude/skills/` 下直接新建的本地目录互不干扰，自动识别展示在 **🧪 Worktree 试验性技能** 栏，支持一键 **转正为本仓共享** 或 **升为 Global**。
4. **双层兜底复原机制（随时可退回纯物理文件夹）**：
   - **脱离软链实体化（`materialize`）**：随时将单个项目（含其 Worktree）、Global 或全量目录的所有软链与 `skills.json` 挂载一键替换为包含**最新文件**的独立物理文件夹。
   - **全量备份包 + 独立零依赖 `restore_here.py`**：每次集中整理前自动生成全量物理备份包，包内自带不依赖本项目的 `restore_here.py`，即使删除本项目仍可按项目级或全量一键复原。

## 启动与常用命令

```bash
# 启动 Web UI（默认 http://127.0.0.1:8666）
python3 ~/.codebuddy/bin/skill_manager.py

# 兜底脚本 1：将指定项目（或 global / all）脱离软链，原地复原为最新独立实体目录（默认 Dry-Run，加 --apply 执行）
python3 skill_restore.py materialize --target my-app
python3 skill_restore.py materialize --target my-app --apply
python3 skill_restore.py materialize --target all --apply

# 兜底脚本 2：手动创建全量物理备份包 / 查看备份包 / 按项目恢复
python3 skill_restore.py backup --label before-cleanup
python3 skill_restore.py list
python3 skill_restore.py restore <bundle_id> --target my-app --apply
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
