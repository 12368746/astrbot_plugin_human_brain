"""用 python -m unittest discover -s tests 运行，不需要启动 AstrBot。"""
import sys
import unittest
from unittest.mock import MagicMock, patch


# 仅替代 AstrBot 的导入和注册，直接运行插件的状态计算。
with patch.dict(sys.modules, {
    "astrbot.api": MagicMock(),
    "astrbot.api.event": MagicMock(),
    "astrbot.api.provider": MagicMock(),
    "astrbot.api.star": MagicMock(Star=object),
}):
    from main import HumanBrain


class AppraisalTest(unittest.TestCase):
    def setUp(self):
        self.brain = HumanBrain.__new__(HumanBrain)

    def appraise(self, text):
        state = self.brain._default("test")
        self.brain._appraise(state, text, state["last_tick"], "test")
        return state

    def test_neutral_phrases_do_not_change_mood_or_relationship(self):
        neutral = self.appraise("我今天买了酸奶")
        for text in ("我今天买了牛奶", "牛肉面", "我在养牛", "蜗牛", "我在做垃圾分类",
                     "下楼倒垃圾", "你一点也不笨", "你并不傻", "你没那么蠢", "你不讨厌",
                     "不算太笨", "你不是垃圾", "我不喜欢你", "你不太聪明"):
            with self.subTest(text=text):
                state = self.appraise(text)
                for key in ("chem", "emo", "rels", "hab", "rpe"):
                    self.assertEqual(state[key], neutral[key], key)

    def test_praise_still_counts_once(self):
        for text in ("牛！", "你真牛", "你真的牛", "太牛了吧", "牛逼", "我买了牛奶，你真牛啊！"):
            with self.subTest(text=text):
                state = self.appraise(text)
                self.assertEqual(state["hab"]["praise"]["n"], 1)
                self.assertGreater(state["rels"]["test"]["bond"], 50)
                self.assertIn("兴头很足", self.brain._describe(state, "test"))

    def test_insults_still_count_after_neutral_or_negated_words(self):
        for text in ("垃圾！", "你是个垃圾", "你这个垃圾", "你真笨", "你不笨，但你真蠢", "倒完垃圾你就滚"):
            with self.subTest(text=text):
                state = self.appraise(text)
                self.assertGreater(state["emo"]["anger"], 0)
                self.assertGreater(state["rels"]["test"]["resent"], 0)

    def test_milk_does_not_weaken_later_praise(self):
        state = self.appraise("我今天买了牛奶")
        self.brain._appraise(state, "你真棒", state["last_tick"] + 60, "test")
        self.assertEqual(state["hab"]["praise"]["n"], 1)
        self.assertEqual(state["chem"], self.appraise("你真棒")["chem"])
