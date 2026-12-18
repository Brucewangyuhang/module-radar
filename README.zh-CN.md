# Module Radar（圆盘模块冲突雷达）

[English README](./README.md) | [详细架构设计](./docs/ARCHITECTURE.md) | [通用 Agent Skill](./skills/module-radar/SKILL.md)

**Module Radar** 是一个**零第三方依赖的本地 Web 监控服务 + 跨平台通用 AI Agent Skill**。它能够自动扫描当前加载的项目并绘制成**同心圆盘模块图（旭日雷达图）**；当多个 AI 编程助手（Antigravity、Claude Code、Cursor、Codex、Gemini CLI 或手动编辑）同时修改项目代码时，被改动的圆盘扇区会**实时点亮**，并用三种颜色直观呈现冲突态势：

- 🟢 **绿色（无冲突 / 安全独占）**：当前仅有 **1 个 Agent** 修改该文件或模块。
- 🔵 **蓝色（兼容修改 / 安全协同）**：多个 Agent 同时修改**同一模块下的不同子文件**，或修改**同一文件内互不重叠的行区间**（可无损自动合并）。
- 🔴 **红色（冲突告警 / 高危重叠）**：多个 Agent 正在修改或申报**同一文件的重叠行区间**（或跨 Git Worktree 发生 Hunk 碰撞），圆盘扇区红色呼吸闪烁，并在命令行提前发出冲突拦截告警。

---

## 设计初衷：为什么采用「独立本地 Web 服务 + 通用 Skill」？

在多 Agent 并行开发场景下，开发者经常同时开启多个工具（例如终端跑着 **Claude Code**、IDE 用着 **Cursor** 或 **Antigravity** 派生子 Agent、同时自己还在编辑器里手改代码）。如果把可视化锁死在单一软件内部，它就无法感知外部软件的改动。

将状态中心设计为一个轻量的本地 Web 服务（默认 `http://localhost:7890`），配合所有主流 Agent 通用的 `SKILL.md` 与 Git 扫描器，即可像**机场空管塔台**一样汇总所有来源的代码改动：

1. **跨软件通用 `SKILL.md`（主动申报 + 事前避让）**：Agent 准备改文件前执行 `claim` 预检行号，若撞上其他 Agent 的活跃修改区，立即收到 🔴 冲突提示并主动避让；修改完成后执行 `report` 打卡。
2. **Git Diff + 多 Worktree 全量无截断监听（v0.2.0 升级）**：基于 `git ls-files` 毫秒级索引数千文件的超大型仓库（原生遵循 `.gitignore` 与 `.radarignore`），采用 `sqrt` 阻尼圆盘角度与子目录 LOD 自适应折叠，既不漏掉任何模块，又保证发生改动的文件 100% 独立高亮弹出。
3. **跨机器双端同步 + 落盘前精确行号预测（`hooks/radar_hook.py` v0.2.0）**：在 `PreToolUse` 落盘前自动反查 `Target` / `Edits` / `old_string` 在原文件中的精确行区间（彻底告别整文件误报红灯）；客户端本地自动对齐 Git 相对路径与 `git diff`，完美支持 **本地 Mac IDE + 远程 Linux 开发机（如 `0.0.0.0:7890`）** 跨机器汇总到同一张圆盘。
4. **TTL 自动消退 + C++ 头文件/接口契约耦合提示**：提交（`git commit`）或超时后自动熄灯归零；针对 `.h` / `.hpp` / `.proto` / `.msg` / `.d.ts` 接口变更自动发出跨文件编译耦合预警。

---

## 快速上手

### 1. 一键启动圆盘 Web 服务

无需安装任何 `pip` 或 `npm` 依赖（仅需 Python 3.8+）：

```bash
# 本机启动
python3 radar.py serve --project /你的项目路径 --port 7890

# 远程开发机常驻启动（同时接收本机与远程多 Agent 上报，可通过 MODULE_RADAR_URL 指向该地址）
python3 radar.py serve --project /你的项目路径 --host 0.0.0.0 --port 7890 --exclude "Log,outputs,thirty_party"
```

在浏览器（或 IDE 右侧内嵌浏览器面板）打开 **http://localhost:7890** 即可看到当前项目的实时圆盘模块雷达（页面内置**「多 Agent 模拟演示」**开关，一键体验红/蓝/绿动态切换）。

### 2. 多 Agent 命令行协同示例

```bash
# Agent-1 申报修改 src/auth/jwt.ts 第 40~68 行 -> 返回 🟢 GREEN（无冲突）
python3 radar.py claim --agent "claude-auth" --file "src/auth/jwt.ts" --lines 40-68 --summary "重构 verifyToken 签名"

# Agent-2 尝试修改同一文件第 52~80 行 -> 返回 🔴 RED 冲突警告（退出码 2，提醒 Agent 避让！）
python3 radar.py claim --agent "cursor-api" --file "src/auth/jwt.ts" --lines 52-80 --summary "调整 Token 返回载荷"

# Agent-3 修改同一文件第 95~120 行 -> 返回 🔵 BLUE 兼容修改（行区间无交集）
python3 radar.py claim --agent "agy-ui" --file "src/auth/jwt.ts" --lines 95-120 --summary "补充辅助类型导出"

# 修改落盘后，可直接用 --lines auto 自动从 git diff 提取真实改动行区间
python3 radar.py report --agent "claude-auth" --file "src/auth/jwt.ts" --lines auto --summary "完成 verifyToken 重构"
```

### 3. 安装为全局或项目级通用 Skill

```bash
# 安装到 Antigravity / Gemini 全局技能目录
ln -s "$(pwd)/skills/module-radar" ~/.gemini/config/skills/module-radar

# 或放到任意项目的 .agents/skills/ 目录供所有兼容 Agent 自动识别
mkdir -p /你的项目路径/.agents/skills
ln -s "$(pwd)/skills/module-radar" /你的项目路径/.agents/skills/module-radar
```

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
