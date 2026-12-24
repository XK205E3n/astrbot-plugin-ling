import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core.schedule import AT_WAIT, wake_delay  # noqa: E402
from ling_core.transcript import Msg  # noqa: E402

T = 1_800_000_000.0


def msg(dt, user="a", text="", **kw):
    return Msg(chat="g", msg_id=str(dt), time=T + dt, user_id=user, name=user, text=text, **kw)


class AtWaitTests(unittest.TestCase):
    def delay(self, pending, dt):
        return wake_delay(pending, pending, talk_value=.2, names=["翎"], now=T + dt)

    def test_bare_at_waits_five_seconds(self):
        at = msg(0, text="@翎", at_self=True, spoken_text="")
        self.assertEqual(self.delay([at], 0), AT_WAIT)
        self.assertEqual(self.delay([at], 5), 0)

    def test_question_after_at_is_immediate(self):
        at = msg(0, text="@翎？", at_self=True, spoken_text="？")
        self.assertEqual(self.delay([at], 0), 0)

    def test_same_sender_continuation_wakes_immediately(self):
        at = msg(0, text="@翎", at_self=True, spoken_text="")
        followup = msg(2, text="在吗", spoken_text="在吗")
        self.assertEqual(self.delay([at, followup], 2), 0)

    def test_unrelated_chatter_does_not_count_or_reset_deadline(self):
        at = msg(0, text="@翎", at_self=True, spoken_text="")
        chatter = msg(4, user="b", text="大家好", spoken_text="大家好")
        self.assertEqual(self.delay([at, chatter], 4), 1)

    def test_repeated_bare_at_keeps_original_deadline(self):
        at = msg(0, text="@翎", at_self=True, spoken_text="")
        again = msg(4, text="@翎", at_self=True, spoken_text="")
        self.assertEqual(self.delay([at, again], 4), 1)

    def test_media_with_bare_mention_is_immediate(self):
        for m in (msg(0, text="@翎[图片]", at_self=True, spoken_text="", images=["img"]),
                  msg(0, text="@翎[语音]", at_self=True, spoken_text="")):
            self.assertEqual(self.delay([m], 0), 0)

    def test_visible_components_with_bare_mention_are_immediate(self):
        for text in ("@翎[卡片]", "@翎[戳一戳]", "@翎[其他组件]"):
            m = msg(0, text=text, at_self=True, spoken_text="")
            self.assertEqual(self.delay([m], 0), 0)
        forwarded = msg(0, text="@翎", at_self=True, spoken_text="", forward_text="转发内容")
        self.assertEqual(self.delay([forwarded], 0), 0)

    def test_insult_with_bare_mention_is_immediate(self):
        at = msg(0, text="@翎你有病", at_self=True, spoken_text="你有病")
        self.assertEqual(self.delay([at], 0), 0)

    def test_frequency_wake_behavior_is_unchanged(self):
        pending = [msg(i, user=str(i), text="闲聊", spoken_text="闲聊") for i in range(5)]
        self.assertEqual(self.delay(pending, 4), 0)


if __name__ == "__main__":
    unittest.main()
