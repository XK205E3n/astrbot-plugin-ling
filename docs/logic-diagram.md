# 翎运行逻辑示意图

按 v3.26 线上代码绘制（2026-11-07），v3.36、v3.37 的改动已补上。v3.37 起插话轮在聊天记录最后加一段门槛提醒，发送时破折号换成逗号。2026-11-26（v3.53）：QQ 接入换成官方机器人，第一、二节和文件职责表已更新，第三到五节没变。代码改动后同步更新本图。
用词见 [GLOSSARY.md](../GLOSSARY.md)：叫醒、一轮、暖场、接管插件、宿主、影子运行、身份 ID。

## 一、全链路总览：一条群消息怎么到达翎

```mermaid
flowchart LR
    qq["QQ 群友"] --> api["QQ 官方机器人接口"]
    api -- "WebSocket 推送群消息" --> host["AstrBot 宿主<br/>ling-bot.service<br/>(4 核服务器, 7.7 GB 内存)"]
    host --> plugin["接管插件 ling_core<br/>(最高优先级接管全部群消息<br/>宿主默认对话流程已关闭)"]
    plugin -- "runtime.send → platform.send<br/>HTTP 调官方接口, 限速 0.5 秒/条" --> api
    api --> qq
```

宿主只出四样东西：连接、模型路由、人设存储、后台页面。其余群聊行为全在接管插件里（[ADR-0001](adr/0001-astrbot-host-with-takeover-plugin.md)）。
收消息用宿主自带的 `qq_official` 适配器；发消息由插件自己调官方接口，因为适配器的发送会丢引用、管不了被动回复的时限（[ADR-0002](adr/0002-qq-official-bot-platform.md)）。原来的 NapCat 已于 11-26 卸载。

## 二、消息进门：接收与预处理（main.py take_over）

```mermaid
flowchart TD
    ev["宿主事件<br/>(官方平台推来的群消息和私聊, priority=sys.maxsize 接管)"]
    ev --> parse["platform.official_msg: 官方报文→文字<br/>@/图片占位/引用原文/卡片/表情<br/>群名片和QQ昵称都记, 身份 ID 当 user_id"]
    parse --> voice["有语音?<br/>voice.transcribe 转文字<br/>(stt 模型, 20秒超时)"]
    voice --> card["是B站分享卡片?<br/>卡片不带链接, 按标题搜出BV号<br/>后台预看"]
    card --> store["transcript.add 写入 SQLite<br/>(每聊天留300条, 内存缓存)"]
    store --> img["有图片?<br/>images.store:<br/>1. 下载原图存本地(按内容哈希命名)<br/>2. 每张图调识图模型出描述<br/>3. 打梗图/兴趣梗图标签"]
    store --> file["有文件?<br/>platform.cache_files 收到就存本地<br/>(官方给的地址会过期)"]
    img --> rec["后台: 贴纸收集 + 图片记忆比对<br/>(认得的形象写回描述)"]
    img --> sched["_schedule: 决定何时叫醒"]
```

v3.53 起官方通道收不到、也不再处理：群友撤回的通知、合并转发（只看得到占位）、戳一戳、好友申请和群邀请。没登记群号的群（映射表里没有）记下但不往下走。

**这一段的开销**：每张新图 1 次识图模型调用（后台，不挡消息记录）；转发按张数拉 API。图片原文和缩小版都落盘，QQ 链接失效后仍可读。

## 三、调度：什么时候开一轮（schedule.py wake_delay）

```mermaid
flowchart TD
    s["_schedule"] --> at{"被@/引用翎/<br/>叫她名字/私聊?"}
    at -- 是 --> now["马上叫醒 (裸@再等5秒)"]
    at -- 否 --> cnt{"攒够 talk_value 条?<br/>(0.2 → 5条)"}
    cnt -- 否 --> wait["按平均发言间隔折算等待<br/>熟人对她说话15分钟内→最多再等60秒<br/>她刚说完3分钟内有人接话→同上<br/>判断还在跟她说的(v3.36)→等8秒,最多12秒"]
    cnt -- 是 --> now
    now --> turn["开一轮 _turn"]
    wait -->|"到点前又来消息→重算"| s
```

暖场是另一条路：后台每 5 分钟检查一次，群里安静够久（默认 4 小时起，没人接就翻倍，最多 24 小时）、不在深夜时段，就带最新话题素材叫醒一次。

## 四、一轮的生命周期：翎怎么想、怎么说（_generate_turn）

```mermaid
flowchart TD
    t0["① 取人设<br/>(宿主人设管理, 主人审过的)"] --> t1
    subgraph prep["② 组装输入 (async)"]
        t1["context_blocks 附加段落:<br/>记忆召回(向量+全文RRF, 5秒超时退全文)<br/>相册/说话习惯等注册进来的段落"]
        t2["prompt.render 聊天记录渲染:<br/>时间戳+短编号m1..mN+引用+撤回标记<br/>最多60条/3小时窗口"]
        t3["visual_context 图片输入:<br/>本轮新图逐张带来源标签<br/>动图抽11帧/长图切片/大图缩到1024"]
    end
    prep --> loop
    subgraph loop["③ agent_loop 工具循环 (最多128步)"]
        m["主答模型调用<br/>(deepseek-v4.1-flash)"] --> tool{"调工具?"}
        tool -- 是 --> exec["执行工具<br/>(搜索/画图/沙箱/记忆等)"] --> inject["工具期间来的新消息<br/>作为补充输入插入"] --> m
        tool -- 否 --> draft["得到草稿"]
    end
    draft --> check
    subgraph check["④ 发送前校对链 (每种都可能是一次模型调用)"]
        c1["reply_scope: 答非所问? 窄问题重写"]
        c2["grounding.check_ai: 认错AI/编制作方式?"]
        c3["check_comfort: 倾诉语境删句"]
        c4["check_risk: 没依据的风险比例"]
        c5["needs_review/repair: 经历/完成动作核查"]
        c6["check_wording: AI 味字眼, 命中才改"]
    end
    check --> filt
    subgraph filt["⑤ 输出过滤 (纯本地, 不调模型)"]
        f1["撤回目标剔除"]
        f2["回应旧消息目标剔除"]
        f3["重复句过滤 (与近期实发/影子候选比对)"]
        f4["梗图回应精简 (最多一条, 24字内)"]
    end
    filt --> say{"⑥ 有可发内容<br/>且不是影子模式?"}
    say -- 是 --> send["runtime.send 发送<br/>限速排队→QQ确认→回执入档"]
    say -- 否 --> silent["沉默 / [不说]"]
    send --> log
    silent --> log["⑦ turns.add 全量决策入档<br/>(输入/草稿/工具/校对/回执<br/>给后台「对话与决策」页看)"]
```

**一轮的钱和时间花在哪**（第 1663 轮实测：145 个图片输入、95,188 输入 token、22.6 秒）：

| 开销来源 | 说明 |
|---|---|
| 主答模型调用 | 至少 1 次；调工具就更多。输入 = 系统提示 + 聊天渲染 + 图片 |
| 图片输入 token | 动图每张 11 帧；一条大转发可以滚到上百个图片输入 |
| 校对模型调用 | 最多 5 种（scope/ai/comfort/risk/repair），每种命中才调 |
| 记忆召回 | 每轮 1 次向量计算（5 秒超时），另有便宜模型整理记忆（攒 40 条或安静 30 分钟触发） |
| 识图模型调用 | 收图时就发生（不在轮内，但同价） |
| 进度播报 | 长任务向请求人发估计（ling_progress） |

## 五、常驻后台（不随轮次走）

| 进程/循环 | 做什么 | 频率 |
|---|---|---|
| 暖场循环 | 检查各群安静时长，决定要不要起话题 | 每 5 分钟 |
| 记忆整理 tick | 攒批消息→便宜模型出笔记；够 8 条重写人物印象 | 每分钟检查 |
| 图片记忆 prepare | 启动时给参考图算向量（40 张，后台） | 启动一次 |
| relay HTTP 服务 | 本机脚本发图入口（127.0.0.1，HMAC 口令） | 常驻 |
| 后台页面 API | /ling_core/chats、/ling_core/turns | 按需 |
| 工具各自的后台 | 相册同步、贴纸收集、画图队列、召回缓存 | 各自管理 |

## 六、文件职责速查（主流程，共约 4400 行）

| 文件 | 行数 | 一句话职责 |
|---|---|---|
| main.py | 872 | 事件入口、一轮总控、发送、后台 API |
| platform.py | 349 | QQ 官方机器人平台：群号和身份 ID 的映射、官方消息解析、调官方接口发消息（被动回复时限、主动消息、富媒体上传、群资料缓存） |
| grounding.py | 244 | 发送前校对（经历/风险/AI 归属/倾诉删句） |
| images.py | 209 | 图片落盘、缩图、动图抽帧、长图切片、识图调度 |
| turn_context.py | 203 | 选上下文、梗图判定、回应目标、重复过滤 |
| sandbox_io.py | 182 | 沙箱输入下载（只公网）与输出校验 |
| turnlog.py | 178 | 每轮决策记录库 + 旧 MaiBot 对照读取 |
| transcript.py | 165 | 聊天记录库（撤回同步、梗图机会） |
| visual_context.py | 151 | 图片输入组装（来源标签、防重复） |
| requests.py | 149 | 好友申请/群邀请审批 |
| relay.py | 145 | 本机发图中转服务 |
| forward.py | 136 | 合并转发读取渲染 |
| prompt.py | 131 | 系统提示拼装 + 聊天记录渲染 + 旧话摘要 |
| output.py | 129 | 草稿拆段、引用标记、媒体行解析 |
| reply_scope.py | 119 | 窄问题/答非所问重写 |
| agent_loop.py | 108 | 宿主工具循环适配（计时、新消息注入点） |
| runtime.py | 123 | 全局运行时（发送限速、工具取配置；官方通道在这里转给 platform.send） |
| schedule.py | 92 | 叫醒时机 |
| warmup_topics.py | 78 | 暖场话题（兴趣词→搜索→新鲜度过滤） |
| browser.py | 53 | 隔离浏览器读页 |
| voice.py / github_mirror.py / warmup.py / session.py / cards.py / mode.py | 30± | 语音转写 / GitHub 镜像 / 暖场判定 / 会口头 / 卡片预览 / 影子模式 |
| memory/ (4 文件) | 575 | 记忆存储（SQLite+向量+全文）、整理、图片认人 |
| tools/ (17 文件) | 2340 | 翎的工具：画图、相册、贴纸、搜索、沙箱、记忆等 |

## 七、影子运行与暂停群

- 影子模式按聊天生效：完整跑每一轮，候选只进日志不发送（`shadow.jsonl` + turns 库），不进聊天历史和记忆。
- 暂停群：来信只存原文，跳过回复和记忆整理。
- 群聊黑名单制（v3.29）：黑名单 `shadow_groups` 里的群走影子，其余群都真实发送；`shadow` 开关只管私聊。
