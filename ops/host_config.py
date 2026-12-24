"""改宿主 cmd_config.json 里我们关心的几项（服务器上用宿主的 venv 跑）。只动列出的键，其余保持宿主默认。

用法: python host_config.py [--platform-on]
"""
import json
import sys

PATH = "/opt/ling-bot/root/data/cmd_config.json"

c = json.load(open(PATH, encoding="utf-8-sig"))
c["dashboard"]["host"] = "127.0.0.1"
c["disable_metrics"] = True
# NapCat 在 docker 里，经 docker0 网关连过来；token 由主人在后台填
old = next((p for p in c.get("platform", []) if p.get("id") == "napcat"), {})
c["platform"] = [{"id": "napcat", "type": "aiocqhttp", "enable": "--platform-on" in sys.argv,
                  "ws_reverse_host": "172.17.0.1", "ws_reverse_port": 6199,
                  "ws_reverse_token": old.get("ws_reverse_token", "")}]
# 默认对话流程整个关掉：群消息全归接管插件；关掉后被 @ 也不会有宿主自带回复兜底
c["provider_settings"]["enable"] = False
c["provider_ltm_settings"]["group_icl_enable"] = False
c["provider_ltm_settings"]["active_reply"]["enable"] = False
json.dump(c, open(PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("platform enable =", c["platform"][0]["enable"])
