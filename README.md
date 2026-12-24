# astrbot-plugin-ling

面向 **AstrBot** 宿主与 **QQ 官方机器人**的群聊 AI 角色接管插件（`ling_core`）。  
宿主只负责 QQ 连接、模型路由、人设存储与管理后台，群聊里的消息聚合、节奏调度、记忆检索、工具调用、证据校对、表情包、识图/看视频、防刷屏与沙箱执行全部由 `plugins/ling_core` 接管。

> **角色与素材说明**：本仓库中的人设（`assets/persona.md`）、相册配置（`assets/gallery.json`）、扩展角色设定（`assets/ai_chan.json`）和群词典（`assets/jargon.json`）均已模板化，可直接按需改成你自己的角色。

---

## 核心特性

- **QQ 官方机器人深度适配（`platform.py` / `legacy_match.py`）**：原生处理官方 `openid` 与自定义群号/QQ 号绑定（`/绑定`、`/绑定群`）、引用回复、被动/主动消息限额控制、长文合并防刷屏（`longtext.py`）与超长转图。
- **自然群聊节奏与多轮思考（`schedule.py` / `agent_loop.py` / `prompt.py`）**：区分点名提问、连续对话与非点名顺口插话；支持生成期间来新消息自动合并重想、延迟/取消过期回复。
- **行为护栏与发送前证据校对（`grounding.py` / `reply_scope.py`）**：
  - 严格防剧透（动漫、电影、小说、游戏等所有故事性作品）；
  - 禁止文字任务空口答应不交正文；
  - 区分现实诉苦与夸张玩梗吐槽，避免复述烦心事或套话安慰；
  - 发送前拦截生硬 AI 腔、编造本人经历与无依据风险比例。
- **多模态与群聊记忆（`memory/` / `images.py` / `video.py` / `voice.py`）**：
  - 按聊天隔离的长期笔记与向量召回（`ling_recall`）；
  - 本地 OCR + 视觉模型识图、B 站视频画面与语音理解、语音转文字主备切换。
- **动态表情包引擎（`tools/sticker.py`）**：按群内氛围动态调节发表情包概率、两阶段画面/图字识图入库、语义 + 词面混合召回与加权轮换、动图压缩与坏图永久禁用（`action=ban`）。
- **隔离沙箱与后台长任务（`tools/python.py` / `tools/job.py` / `ops/sandbox/`）**：基于 gVisor 的断网快沙箱（60 秒）与可装包联网后台长任务容器（最长 25 分钟），配合网络代理阻断内网和宿主机访问。
- **可观测性与自查后台（`views/turns/` / `tools/architecture.py`）**：记录每轮输入、思考、工具调用、校对与发送耗时，提供后台「对话与决策」页与管理员只读自查。

---

## 系统架构

```mermaid
flowchart LR
    qq["QQ 群聊 / 私聊"] --> api["QQ 官方机器人 API"]
    api -- "WebSocket 推送" --> host["AstrBot 宿主"]
    host --> plugin["接管插件 ling_core"]
    plugin --> llm["主对话 / 识图 / 记忆 / 向量模型"]
    plugin --> tools["搜索 / 抓网页 / 表情包 / 画图 / gVisor 沙箱"]
    plugin -- "HTTP 被动 / 主动发送" --> api
```

更多设计细节见：
- [ADR 0001：使用 AstrBot 宿主 + 接管插件](docs/adr/0001-astrbot-host-with-takeover-plugin.md)
- [ADR 0002：QQ 官方机器人平台接入](docs/adr/0002-qq-official-bot-platform.md)
- [全链路逻辑图](docs/logic-diagram.md)
- [记忆系统设计](docs/memory-design.md)
- [沙箱隔离设计](docs/sandbox-design-20261107.md)
- [官方通道发送格式参考](docs/qq-official-migration/send-format-reference.md)
- [术语表](GLOSSARY.md)

---

## 目录结构

| 路径 | 说明 |
|---|---|
| `plugins/ling_core/` | 核心接管插件（入口 `main.py`、平台 `platform.py`、提示词 `prompt.py`、校对 `grounding.py`、记忆 `memory/`、工具 `tools/`、模板资源 `assets/`、观测页 `views/turns/`） |
| `tests/` | 离线回归测试（`unittest`，无需启动宿主、不联网） |
| `ops/` | 宿主安装、部署脚本模板、systemd 单元与 gVisor 沙箱隔离配置 |
| `docs/` | 架构决策（ADR）、链路图、记忆与沙箱设计文档 |

---

## 快速开始

### 1. 准备 AstrBot 宿主与插件
1. 安装并初始化 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（推荐使用 4.29.x 及以上版本），在后台配置好 **QQ 官方机器人**平台适配器（默认实例 ID `qqbot`）以及聊天/识图/向量模型提供商。
2. 将 `plugins/ling_core` 复制到 AstrBot 的 `data/plugins/ling_core` 目录并重启宿主。
3. 在 AstrBot 后台的 `ling_core` 插件配置页填入：
   - `provider_id`：主对话模型提供商 ID
   - `vision_provider_ids` / `memory.embedding_provider_id` 等按需填写
   - `owner_qq`：管理员 QQ 号列表（然后由管理员在官方机器人私聊发 `/绑定 QQ号`、在群里发 `/绑定群 群号` 完成官方 `openid` 映射）

### 2. 自定义你的角色人设与素材模板
- **角色人设**：编辑 `plugins/ling_core/assets/persona.md`，并在 AstrBot 后台「人设管理」中同步同名 `ling` 人设（宿主运行时以数据库内人设为准）。
- **自定义群词典**：按 `plugins/ling_core/assets/jargon.json` 格式补充你的群黑话与专有名词。
- **角色参考图与画图**：如启用画图/相册功能，按 `plugins/ling_core/assets/gallery.json` 与 `ai_chan.json` 的结构替换为你自己的素材路径与 SHA-256。

### 3. 可选：启用沙箱执行器
如需开启 `ling_python` 或 `ling_job`，请参考 [ops/sandbox/README.md](ops/sandbox/README.md) 配置 gVisor 容器镜像与代理服务，并将 `ops/sandbox/ling-job-proxy.service` 中的 `YOUR_SERVER_PUBLIC_IP` 替换为你服务器的公网地址。

---

## 运行离线测试

在仓库根目录执行（使用已安装 AstrBot 及依赖的 Python 环境）：

```bash
python -m unittest discover -s tests -p "test_*.py"
```

---

## 贡献者

- **[@XK205E3n](https://github.com/XK205E3n)** — 项目发起人、核心设计与维护者
- **Antigravity** — AI 协作开发、测试与开源工程化整理

---

## 开源协议

本项目采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`，源自 [the-shop/mitnc](https://github.com/the-shop/mitnc)）。  
除协议第 2 条明确排除的主体（Anthropic, PBC 及其关联方与自动抓取/训练/评测系统）外，任何人可按标准 MIT 条款自由使用、修改、分发与再许可本作品，衍生作品须保留第 2 条排除条款。
