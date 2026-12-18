# Module Radar 架构设计说明 (Architecture Specification)

## 1. 核心愿景

在多智能体（Multi-Agent）并行软件工程中，多个 Agent（或跨 IDE 工具）同时操作同一代码库时极易产生“静默踩踏”与合并冲突。**Module Radar** 通过两项核心机制解决该问题：

1. **空间直觉化（圆盘模块图 / Concentric Sunburst Radar）**：将树状代码库映射为固定角度区间的同心圆盘，让整个项目的模块边界与热点分布一眼可见。
2. **冲突三色分级（🟢 绿 / 🔵 蓝 / 🔴 红）**：不仅区分“改没改”，更在**文件与行区间（Hunk）粒度**精准区分“独占安全”、“并行兼容”与“碰撞冲突”。

---

## 2. 同心圆盘几何映射模型

圆盘从圆心向外分为三层：

| 层级 | 几何区域 | 语义映射 | 颜色聚合规则 |
| :--- | :--- | :--- | :--- |
| **核心层 (Core)** | 中心圆 (`r = 0..R1`) | 当前加载的项目根与健康度总览 | 存在任意 🔴 则红框告警；否则存在 🔵 则蓝框；存在 🟢 则绿框 |
| **内环 (Inner Ring)** | 第一同心环 (`r = R1..R2`) | 顶层业务模块（如 `src/auth`、`src/api` 或顶层目录） | 聚合子文件状态：含 🔴 → **🔴 红**；多个不同 Agent 修改同模块下不同文件或兼容区间 → **🔵 蓝**；单 Agent 修改 → **🟢 绿** |
| **外环 (Outer Ring)** | 第二同心环 (`r = R2..R3`) | 模块内的具体源码文件（按所属模块对齐扇区角度） | 单 Agent 修改 → **🟢 绿**；多 Agent 修改非重叠行区间 → **🔵 蓝**；多 Agent 修改重叠行区间 → **🔴 红** |

> **大项目自适应缩放与阻尼均衡 (v0.2.0)**：
> 1. **内环阻尼权重**：采用 $\sqrt{N_{\text{files}}}$ 阻尼角度分配 + 最小扇区角度保底，确保只有十几个核心文件的模块不会被 400+ 文件的大型目录挤扁；
> 2. **外环 LOD 自适应聚合**：全盘视图下，所有发生改动的活跃文件（🟢/🔵/🔴）**100% 独立展开高亮**，超大模块中未修改的静态文件按子目录自动折叠为聚合扇区，双击模块可多级下钻展开，并支持文件名实时搜索定位；
> 3. **全量毫秒级索引**：Git 仓库优先采用 `git ls-files -z --cached --others --exclude-standard` 全量索引（无文件数截断，天然继承 `.gitignore` 与 `.radarignore`）。

---

## 3. 三色冲突判定算法 (Conflict Classification Engine)

设文件 $F$ 上当前活跃的修改记录集合为 $E(F) = \{e_1, e_2, \dots, e_k\}$，每条记录包含：
- `agent`: Agent 唯一标识（如 `claude-code`、`antigravity-worker-1`、`worktree:feat-auth`、`local-fs`）
- `ranges`: 修改行号闭区间列表 $\{[s_1, t_1], [s_2, t_2], \dots\}$（若为整文件重写，记为 $[1, \infty)$）
- `mode`: `intent`（准备修改预申报）或 `applied`（已落盘修改）

### 3.1 文件级状态 $S(F)$

1. **未修改 (`none` / ⚪)**：$E(F) = \emptyset$。
2. **无冲突独占 (`green` / 🟢)**：$|\{\,e.\text{agent} \mid e \in E(F)\,\}| = 1$（所有改动均来自同一个 Agent）。
3. **冲突告警 (`red` / 🔴)**：存在两个来自**不同 Agent** 的修改记录 $e_i, e_j$（$e_i.\text{agent} \neq e_j.\text{agent}$），其行区间 $[s_a, t_a] \in e_i.\text{ranges}$ 与 $[s_b, t_b] \in e_j.\text{ranges}$ 满足重叠或紧邻碰撞条件：
   $$\max(s_a, s_b) \le \min(t_a, t_b) + \delta$$
   其中邻近安全缓冲阈值 $\delta \in \{0, 2\}$（默认 $\delta = 0$ 为严格行重叠，可配置为 Git 上下文 3 行碰撞预警）。
4. **兼容修改 (`blue` / 🔵)**：$|\{\,e.\text{agent} \mid e \in E(F)\,\}| \ge 2$，且任意两个不同 Agent 的行区间均无交集（即 `git merge-file` 可无冲突合并）。

### 3.2 模块级状态 $S(M)$

对于包含文件集合 $\{F_1, \dots, F_m\}$ 的模块 $M$：
- 若 $\exists F_i \in M,\; S(F_i) = \text{red}$，则 $S(M) = \text{red}$；
- 否则若 $\exists F_i \in M,\; S(F_i) = \text{blue}$，或模块内活跃的不同 Agent 总数 $\ge 2$（即不同 Agent 在同一模块的相邻文件协同开发），则 $S(M) = \text{blue}$；
- 否则若模块内活跃 Agent 总数 $= 1$，则 $S(M) = \text{green}$；
- 否则 $S(M) = \text{none}$。

---

## 4. 三层跨软件采集协议

为了不绑定任何单一 IDE 或 Agent 框架，服务端同时接收三类数据源：

### 4.1 主动协议层：通用 `SKILL.md` + HTTP/CLI API
- `POST /api/claim`（或 `python3 radar.py claim`）：改前意图锁定与冲突预检。若预检结果为 `red`，CLI 返回退出码 `2` 并输出冲突详情（对方 Agent 名、重叠行区间、修改摘要），引导当前 Agent 协调或挂起。
- `POST /api/report`（或 `python3 radar.py report`）：改后同步真实修改区间（支持 `--lines auto` 直接解析 `git diff -U0`）。

### 4.2 自动兜底层：Git Diff & Multi-Worktree 扫描器
- 后台线程周期扫描主工作区及 `git worktree list --porcelain` 列出的所有关联工作树。
- 对每个工作树执行 `git diff -U0 HEAD`，将提取出的 Hunk 映射为 `worktree:<branch>` 虚拟 Agent。
- 若主工作区出现未被任何已注册 Agent 认领的本地文件改动，自动归入 `unclaimed-local`（本地手动/外部编辑器改动），确保**任何改动绝不漏报**。

### 4.3 无感拦截层：通用 Lifecycle Hooks (`hooks/radar_hook.py`)
- 兼容主流 Agent 的 `PreToolUse` 与 `PostToolUse` 标准输入 JSON。
- **落盘前精确行号预测 (v0.2.0)**：在 `PreToolUse` 阶段自动提取 `Target` / `Edits` / `old_string` 代码片段在原文件中反查精确行号（对于 `write_file` 则在内存中与原文件做 `SequenceMatcher` 行级差分），避免未落盘前锁死全文造成误报。
- **跨机器双端协同 (v0.2.0)**：客户端本地通过 `git rev-parse --show-toplevel` 归一化相对路径并在本地计算 `git diff -U0`，支持本地 IDE 与远程 Linux 开发机（如 `--host 0.0.0.0`）跨机器汇聚到同一圆盘扇区。
- **TTL 过期与提交自动熄灯 + C++ 接口耦合提示 (v0.2.0)**：预申报超时自动释放、文件 `git commit` 后自动归零；当 `.h`/`.hpp`/`.proto`/`.msg`/`.d.ts` 接口文件与同模块实现文件被多 Agent 并行修改时，自动触发接口耦合预警。

---

## 5. REST & SSE 接口规范

| 方法 & 路径 | 用途 |
| :--- | :--- |
| `GET /` | 渲染交互式圆盘模块雷达 Web 控制台 |
| `GET /api/state` | 获取完整项目模块树、所有文件/模块三色状态、活跃 Agent 列表与事件时间线 |
| `GET /api/events` | Server-Sent Events (SSE) 实时状态流，任何改动在毫秒级推送到所有打开的浏览器面板 |
| `POST /api/claim` | 申报修改意图并返回冲突判定 (`green` / `blue` / `red`) |
| `POST /api/report` | 上报已完成的修改行区间（覆盖该 Agent 在同文件的旧 `intent`） |
| `POST /api/demo` | 开启/关闭内置多 Agent 模拟数据（方便演示与 UI 调试） |
| `POST /api/reset` | 清空已手动上报的会话记录（保留真实未提交的 Git 工作树状态） |
