"""黑名单和影子回复是两张名单（11-08 定）。"""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("ling_mode_under_test", Path(__file__).resolve().parents[1] / "plugins/ling_core/mode.py")
mode = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mode)


class ModeTests(unittest.TestCase):
    def setUp(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
        from ling_core import platform
        self.platform = platform
        platform._groups.clear()
        platform._groups["a"] = "GROUP_A"
        self.addCleanup(platform._groups.clear)

    def state(self, blacklist=(), replies=()):
        """返回 (不发出去, 完全不反应)。"""
        cfg = {"shadow": False, "official": {"platform_id": "qqbot"},
               "shadow_groups": list(blacklist), "shadow_group_settings": [{"group": g, "enabled": on} for g, on in replies]}
        return mode.is_shadow("qqbot:GroupMessage:GROUP_A", cfg), mode.shadow_paused("qqbot:GroupMessage:GROUP_A", cfg)

    def test_other_groups_speak(self):
        self.assertEqual(self.state(blacklist=["b"], replies=[("c", True)]), (False, False))

    def test_blacklisted_group_reacts_to_nothing(self):
        self.assertEqual(self.state(blacklist=["a"]), (True, True))

    def test_shadow_reply_does_not_need_the_blacklist(self):
        self.assertEqual(self.state(replies=[("a", True)]), (True, False))

    def test_switched_off_entry_is_like_not_added(self):
        self.assertEqual(self.state(replies=[("a", False)]), (False, False))

    def test_blacklist_wins_when_a_group_is_on_both(self):
        for on in (True, False):
            self.assertEqual(self.state(blacklist=["a"], replies=[("a", on)]), (True, True))

    def test_official_groups_follow_the_same_lists(self):
        # 官方通道：登记过群号的群和以前一样按两张名单算；没登记群号的只记不回。
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
        from ling_core import platform
        platform._groups.clear()
        platform._groups["900000003"] = "GRPOPENID"
        self.addCleanup(platform._groups.clear)
        official, cfg = "qqbot:GroupMessage:GRPOPENID", {"shadow": False, "shadow_groups": [], "shadow_group_settings": []}
        self.assertFalse(mode.is_shadow(official, cfg))                                    # 不在任何名单里：正式发言
        cfg["shadow_groups"] = ["900000003"]
        self.assertEqual((mode.is_shadow(official, cfg), mode.shadow_paused(official, cfg)), (True, True))    # 黑名单按群号生效
        cfg.update(shadow_groups=[], shadow_group_settings=[{"group": "900000003", "enabled": True}])
        self.assertEqual((mode.is_shadow(official, cfg), mode.shadow_paused(official, cfg)), (True, False))   # 影子回复按群号生效
        cfg["shadow_group_settings"] = []
        self.assertTrue(mode.is_shadow("qqbot:GroupMessage:UNREGISTERED", cfg))            # 没登记群号：只记不回
        self.assertFalse(mode.is_shadow("napcat:GroupMessage:900000003", cfg))             # 未切换为官方群按私聊开关

    def test_private_chats_follow_their_own_switch(self):
        cfg = {"shadow": True, "shadow_groups": ["5"], "shadow_group_settings": [{"group": "5", "enabled": False}]}
        self.assertTrue(mode.is_shadow("napcat:FriendMessage:5", cfg))
        self.assertFalse(mode.shadow_paused("napcat:FriendMessage:5", cfg))
        self.assertFalse(mode.is_shadow("napcat:FriendMessage:5", {**cfg, "shadow": False}))


if __name__ == "__main__":
    unittest.main()
