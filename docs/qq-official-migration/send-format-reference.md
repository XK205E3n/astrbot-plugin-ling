# QQ 官方机器人发送参考（实测版）

2026-11-20 实测整理，接口以当日行为为准。实测脚本与素材：`ChatBot/spikes/qqbot-smoke/`（send_smoke.py 发送矩阵、prep_assets.py 素材生成、smoke.py 收消息监听，send.log/smoke.log 是原始记录）。真实 openid 对照见 [plan.md](plan.md) 实测记录。

## 鉴权与地址

1. 取 token：`POST https://api.bot.qq.com/app/getAppAccessToken`，body `{"appId": ..., "clientSecret": ...}`，返回 `access_token`（约 7200 秒，建议按 80% 提前刷新）。
2. 业务 API 前缀 `https://api.sgroup.qq.com`，请求头 `Authorization: QQBot <access_token>`，JSON body。
3. 业务失败返回 4xx + `{code, message}`；成功返回消息对象（含 `id` 和 `ext_info.ref_idx`）。

## 群消息：POST /v2/groups/{group_openid}/messages

| 目标 | payload | 实测 |
|---|---|---|
| 纯文本 | `{"msg_type": 0, "content": "...", "msg_seq": 随机}` | ✅ |
| markdown | `{"msg_type": 2, "markdown": {"content": "..."}, "msg_seq"}` | ✅（加粗/换行/@标签） |
| @某人 | markdown content 内嵌 `<qqbot-at-user id="openid" />`（纯文本模式无效） | ✅ |
| 富媒体 | `{"msg_type": 7, "media": {"file_info": "..."}, "content": "可选配文", "msg_seq"}` | ✅ |
| 被动回复 | 上述任一 payload 加 `"msg_id": <入站消息id>`；同一 msg_id 靠 msg_seq 区分，群内 5 分钟/5 条 | 未单测（AstrBot 已实现） |
| 引用回复 | 加 `"message_reference": {"message_id": "REFIDX_..."}`（REFIDX 取自入站消息 `message_scene.ext` 的 `msg_idx=`，不是消息 id 本身） | 未单测（AstrBot 已实现） |

要点：主动消息＝不带 msg_id；每条消息只带一个媒体；msg_seq 用随机数即可。

## 富媒体上传：POST /v2/groups/{group_openid}/files

body：`{"file_type": 1, "file_data": "<base64>", "srv_send_msg": false, "file_name": "可选，file_type=4 时当显示名"}`。file_type：**1 图 / 2 视频 / 3 语音 / 4 文件**。URL 转存用 `"url"` 代替 `file_data`（QQ 服务器去拉，拉不到局域网地址）。返回 `{"file_info", "file_uuid", "ttl"}`，file_info 直接填进发消息的 media 字段。

实测通过的上传格式（素材均为几十 KB 小文件）：

| file_type | 格式 | 结果 |
|---|---|---|
| 1 图 | JPG / PNG / GIF 动图 / WEBP / 长图 PNG 750×3000 | ✅ 全过 |
| 2 视频 | MP4（H.264+AAC，faststart） | ✅ |
| 3 语音 | MP3 / WAV（原始 PCM） | ✅ 客户端直接能播放（主人 11-20 实机确认），无需转 silk |
| 4 文件 | TXT / ZIP / PDF（中文名正常） | ✅ |

单聊把地址换成 `/v2/users/{user_openid}/messages` 与 `/v2/users/{user_openid}/files`（未实测，AstrBot 同路径已实现）。

## 配额与频控（实测采用的保守值）

- 主动消息：每群 20 条/分钟、1000 条/天（认证 bot 维度 60 条/分钟）。矩阵实测按 3 秒/条零失败。
- 被动回复：群 5 分钟窗口 5 条；单聊 60 分钟 4 条。
- 上传有每日配额（超限错误码 40093002，NeoBot 实测提过）；大文件要走分片上传（AstrBot 的 chunked uploader，阈值见其源码）。

## 收消息侧速查（详见 smoke.log 原始样本）

- 全量群消息事件 `GROUP_MESSAGE_CREATE`（@ 消息也走它）；@ 判定用 `mentions[].bot/is_you` + content 里 `<@openid>` 前缀。
- 发送者带 `username`/`member_nickname`（真实昵称）、`avatar`、`member_role`（owner/admin/member）。
- 图片附件带直链（时效性，尽快下载）+ 宽高字节数；引用消息（message_type=103）的 `msg_elements[0]` 带被引用原文。
- 时间戳为北京时间 ISO8601。
