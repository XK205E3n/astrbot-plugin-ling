"""每个聊天的实际发送模式。黑名单和影子回复是两张名单（11-08 定）：
黑名单 shadow_groups 里的群完全不反应。「各群影子回复」里加了并开着的群，照常生成回复但不发。同时在两边的按黑名单算。
其余群都正式发言。私聊看影子开关。

官方通道的群按映射表换成群号后走同一套名单；没登记群号的官方群只记不回，
等人用 /绑定群 登记，免得刚被拉进去的群没人对过就抢话。"""


def _platform():
    """按包导入 platform；测试用单文件方式加载 mode.py 时退回绝对导入，再不行按无官方状态处理。"""
    try:
        from . import platform
        return platform
    except ImportError:
        try:
            from ling_core import platform
        except ImportError:
            return None
        return platform


def is_shadow(chat: str, cfg: dict) -> bool:
    if not chat.rpartition(":")[0].endswith(":GroupMessage"):
        return cfg["shadow"]
    target = chat.rpartition(":")[2]
    plat = _platform()
    if plat is not None and plat.is_official(chat, cfg):
        target = plat.group_no(target)
        if not target:
            return True
    else:
        return cfg["shadow"]
    return target in cfg.get("shadow_groups", []) or any(
        r["group"] == target and r["enabled"] for r in cfg.get("shadow_group_settings", []))


def paused_shadow_chats(cfg: dict) -> set[str]:
    chats: set[str] = set()
    plat = _platform()
    if plat is not None:
        for group in cfg.get("shadow_groups", []):
            if openid := plat.group_openid(group):
                chats.add(f"{plat.platform_id(cfg)}:GroupMessage:{openid}")
    return chats


def shadow_paused(chat: str, cfg: dict) -> bool:
    return chat in paused_shadow_chats(cfg)
