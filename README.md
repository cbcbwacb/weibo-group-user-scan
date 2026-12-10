# 微言 · Weibo group user scan

> **本地优先的微博群聊归档、跨群用户追踪与可视化阅读客户端**

微博群聊消息刷得快、难检索，重要发言人的观点分散在多个群里，历史图片和文档时间一长也容易找不到。**微言（WeiboChatToWeChat）** 将你指定的微博群聊持续归档到本地 SQLite 数据库，并提供类即时通讯风格的 Web 阅读界面、全文检索、跨群用户追踪、按群 PDF 日报阅读以及结构化导出（Markdown / JSONL）。

所有数据均存储在你的本机，服务默认仅监听 `127.0.0.1`，**纯只读、无发帖/发消息能力**，安全可控。

---

## 核心亮点

- **本地优先与隐私安全**
  - 默认仅绑定 `127.0.0.1` 本机地址并校验请求 `Origin`，彻底隔离外网访问，不提供发送微博消息功能。
  - 在 macOS 原生窗口打开微博官方登录页。扫码、从 Chrome 导入或手动粘贴后，先验证会话并核对账号 UID，再优先存入 **macOS 钥匙串（Keychain）**。
  - 原生窗口扫码后可在后台静默续期。网络故障暂缓重试，微博要求重新认证时提示扫码。

- **稳健的增量抓取与分批历史回填**
  - 后台服务每 **5 分钟**自动轮询目标群增量新消息，通过消息 ID 拉取增量并去重。归档查询使用 `(created_at, mid)` 复合游标分页。
  - 历史回填按小批次在后台渐进执行，可随时在页面中暂停或继续，**绝不阻塞正常的五分钟增量抓取**。
  - 完整保留普通消息、图片/视频/文件附件、撤回事件、链接卡片及原始 JSON 字段。

- **跨群用户监控与上下文溯源**
  - 按稳定的**微博数字 UID** 监控指定用户（不受改名影响），自动聚合其在多个群中的历史与实时发言，并生成本地提醒事件。
  - 在监控流或搜索结果中点击**「查看上下文」**，即可一键弹出原群聊前后消息并支持上下无限连续滚动。
  - 支持将每位监控用户的发言原子导出为排版清晰的 `messages.md` 和便于程序分析的 `messages.jsonl`。

- **全文检索与多维数据看板**
  - 基于 **SQLite WAL + FTS5**，结合双字索引、发送者及小时聚合表。原始消息压缩保存，升级后的历史索引在后台构建。
  - 内置统计仪表盘：每日消息趋势、活跃群排行、消息类型分布、**星期 × 小时活跃热力图**、媒体/头像队列健康度与本地磁盘占用一目了然。

- **按群定制 PDF 日报阅读器**
  - 可在设置页为任意已归档群单独开启日报功能并自定义 PDF 文件名前缀，群内一键按日期在线浏览归档 PDF，无需反复翻找聊天记录。

- **智能媒体缓存与按需预览**
  - 图片与视频自动在本地保留最近**一个自然月**并每日清理过期副本，兼顾离线流畅体验与磁盘空间；超期后仍完整保留数据库记录与原始网络链接，点击即可通过 **24 小时临时预览缓存**按需查看原图。
  - 媒体和头像使用有限并发、连接复用及批量状态更新。PDF、文档与头像支持长期本地缓存。

- **原生后台常驻与开放本地 API**
  - macOS 下支持一键安装 `LaunchAgent`，实现开机自启与异常退出自动恢复；内置心跳看门狗防止主循环假死。
  - 提供基于 SSE（`/api/events`）的实时前端状态同步、完整 CLI 工具链及 OpenAPI 文档（`http://127.0.0.1:8765/api/docs`），方便接入个人知识库或工作台。

---

## 系统架构

```mermaid
flowchart LR
    Weibo["微博 WebIM API"] -->|"5 分钟增量轮询 / 分批回填"| Crawler["抓取与解析引擎\n(crawler.py / parser.py)"]
    Crawler --> DB[("SQLite (WAL + FTS5)\nweibo_im.db")]
    DB --> Workers["后台工作队列\n媒体下载 · 头像缓存 · 月度清理"]
    DB --> Exporter["增量/原子导出器\nMarkdown & JSONL"]
    DB --> API["FastAPI 本地服务\n127.0.0.1:8765 + SSE"]
    API --> Web["React + TypeScript\n本地可视化客户端"]
    API --> External["外部个人工作台 / 脚本\n(REST API + /api/docs)"]
```

### 技术栈

| 层级 | 技术选型 |
| :--- | :--- |
| **后端服务** | Python 3.11+ · FastAPI · Uvicorn · SQLite (WAL + FTS5) |
| **抓取与登录** | Requests · macOS WebKit · macOS Keychain |
| **前端界面** | React · TypeScript · Vite · Server-Sent Events (SSE) |
| **包管理与常驻** | `uv` · `npm` · macOS `LaunchAgent` |

---

## 快速开始

### 环境要求

- Python `3.11+`
- [`uv`](https://docs.astral.sh/uv/)
- Node.js `20.19+` 或 `22.12+`（用于构建前端静态资源）
- 原生扫码需要 macOS 14 或更新版本，以及 Xcode 命令行工具（`xcode-select --install`）。Google Chrome 仅用于可选的登录态导入。

### 安装与启动

在项目根目录执行：

```bash
# 1. 安装 Python 依赖
uv sync --locked

# 2. 构建前端界面
(cd web && npm ci && npm run build)

# 3. 启动本地服务
uv run python crawl.py serve --port 8765
```

> 如需后台常驻（macOS 自动安装 `LaunchAgent` 随登录启动）：
> ```bash
> uv run python crawl.py service start
> ```

### 首次配置（4 步完成）

1. **打开本地客户端**：浏览器访问 [http://127.0.0.1:8765](http://127.0.0.1:8765)，进入左侧导航栏的**「设置」**。
2. **登录微博**：在 macOS 上点击「打开微博登录窗口」或运行 `uv run python crawl.py --renew-cookie`，用微博 App 扫码。也可以从 Chrome 导入或粘贴已登录请求的 `Cookie`。
3. **同步群列表**：点击「立即同步群列表」（或运行 `uv run python crawl.py group sync`）。
4. **选择目标群**：在群聊管理中勾选需要归档的群，点击「立即抓取消息」即可开始归档。

---

## 页面功能一览

| 模块 | 功能说明 |
| :--- | :--- |
| **群聊** | 左侧切换已勾选的目标群，中间按日期流式阅读历史消息与图片/视频/文件附件，右侧展示群元信息、回填进度与最近抓取状态。 |
| **监控** | 点击 `＋` 从已归档发送者中搜索或输入微博数字 UID；添加后自动回溯历史并跨群聚合该用户全部发言，支持点击查看原群上下文。 |
| **日报** | 默认关闭。在「设置 → 日报」中为指定群设置 PDF 文件名前缀并保存后，群聊页即出现「查看日报」入口，可按日期在线阅读 PDF。 |
| **搜索** | 支持关键词、群聊、监控用户、起止日期多条件组合检索，结果支持独立分页与一键跳转原群上下文。 |
| **统计** | 可按 7 天 / 30 天 / 90 天 / 全部时间查看每日消息趋势、活跃群排行、消息类型占比、星期×小时热力图、媒体/头像队列与本地存储占用。 |
| **设置** | 一站式管理微博登录、立即抓取、暂停/继续历史回填、同步与勾选目标群、按群配置日报，以及查看后台工作线程运行状态。 |

---

## 常用 CLI 命令

除了 Web 界面，所有核心能力均可通过 `crawl.py` 命令行执行：

```bash
# 后台服务管理（macOS LaunchAgent）
uv run python crawl.py service start        # 启动并安装开机自启
uv run python crawl.py service status       # 查看运行状态与端口
uv run python crawl.py service logs         # 查看最近运行日志
uv run python crawl.py service restart      # 重启服务
uv run python crawl.py service stop         # 停止服务

# 目标群与监控用户管理
uv run python crawl.py group sync           # 同步当前账号可见的群列表
uv run python crawl.py group add <群GID>    # 添加目标群
uv run python crawl.py group list           # 查看已配置的目标群
uv run python crawl.py watch add <用户UID> --name '昵称'
uv run python crawl.py watch list

# 手动抓取、历史回填与媒体处理
uv run python crawl.py crawl                # 立即抓取所有目标群
uv run python crawl.py crawl --gid <群GID> --since 2026-01-01
uv run python crawl.py media download       # 下载待处理媒体
uv run python crawl.py media retry          # 重试失败媒体

# 检索、导出与数据库备份
uv run python crawl.py search '关键词' --limit 50
uv run python crawl.py stats                # 输出 JSON 统计摘要
uv run python crawl.py export               # 导出全部监控用户 (Markdown + JSONL)
uv run python crawl.py backup               # 创建 SQLite 一致性备份
```

更多详细配置（手动获取 Cookie、自定义数据库路径 `--db`、端口修改、故障排查及可选 Hermes 微信通知）请参阅 [使用说明（说明文档.md）](说明文档.md)。

---

## 项目结构

```text
WeiboChatToWeChat/
├── crawl.py                 # CLI 统一入口（服务管理 / 抓取 / 导出 / 备份）
├── weibo_im/
│   ├── api.py               # FastAPI 本地接口、SSE 事件流与静态资源托管
│   ├── service.py           # 后台服务生命周期、定时轮询与多工作线程调度
│   ├── crawler.py           # 微博 WebIM 抓取引擎、增量游标与分批历史回填
│   ├── parser.py            # 原始消息解析（文本/附件/卡片/撤回/模板消息）
│   ├── db.py                # SQLite 存储层（WAL、FTS5 检索、任务队列、统计）
│   ├── auth.py              # 登录态验证、macOS Keychain 与 Chrome 导入
│   ├── WeiboLogin.swift    # macOS 原生登录窗口
│   ├── media.py             # 媒体下载、月度清理与 24h 网络原图预览缓存
│   ├── avatars.py           # 群头像与用户头像本地缓存
│   ├── links.py             # 消息外链文件探测与下载
│   ├── exporter.py          # 监控用户 Markdown / JSONL 原子导出
│   └── types.py             # 消息类型与媒体类型定义
├── web/                     # React + TypeScript + Vite 前端源码
├── tests/                   # 单元测试（核心逻辑与 Cookie 恢复）
└── 说明文档.md               # 完整配置与运维手册
```

运行时产生的数据文件（均已加入 `.gitignore`，不会提交到仓库）：
- `weibo_im.db`：本地 SQLite 主数据库
- `media/`：媒体附件、头像缓存与 24h 临时预览缓存
- `exports/users/`：按监控用户导出的 Markdown 与 JSONL 归档
- `runtime/`：服务 PID、运行元信息、日志与独立浏览器配置

---

## 开发与验证

```bash
# 运行全部后端单元测试
uv run python -m unittest discover -s tests -v

# 构建前端并执行 TypeScript 类型检查
(cd web && npm run build)
```

服务启动后可访问 `http://127.0.0.1:8765/api/docs` 浏览并调试全部 HTTP API。

---

## 注意事项

- **数据范围**：「全部历史」受限于当前登录账号的入群时间及微博服务端接口实际可返回的历史窗口；五分钟检查采用轮询机制，非微博实时推送。
- **合理使用**：本项目仅用于个人已加入群聊的本地只读归档与检索，请妥善保管个人 Cookie，切勿泄露或用于任何违反平台规则的用途。
