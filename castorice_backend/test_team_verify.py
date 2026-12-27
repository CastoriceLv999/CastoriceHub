import unittest
from agent.team_verify import verify_text, arithmetic_target


class VerifyTextTests(unittest.TestCase):
    def test_numbers(self):
        for expr, answer in [
            ("5*(8-3)", "25"),
            ("12 / 8", "1.5"),
            ("0.1+0.2", "0.3"),
            ("计算 9-12 是多少？", "-3"),
            ("What is 44+4?", "48"),
            ("商店有 45 台电脑，售出 11 台后还剩几台？只输出一个整数。", "34"),
            ("仓库原有12件，收到3件后共有几件？", "15"),
        ]:
            self.assertEqual(arithmetic_target(expr), answer, expr)
            self.assertEqual(verify_text(expr, answer)["status"], "passed")
            self.assertEqual(verify_text(expr, "-37")["answer"], answer)

    def test_unsupported(self):
        for v in (
            "2026-10-12",
            "2**10000",
            "__import__('os')",
            "1/0",
            "1/3",
            "+" * 200 + "2",
            "5+3 和 1+1",
            "有32件，售出2箱后还剩几件？",
            "原有5件，售出2件，每件3元，还剩几件？",
            "A: 4+3=7",
            "原有8件，未售出3件后还剩几件？",
        ):
            self.assertIsNone(arithmetic_target(v), v)

    def test_json_and_comparison(self):
        for v in ('{"a":1,"a":2}', "Infinity", '{"a":', "[" * 3000, "1e500"):
            self.assertEqual(verify_text("请输出 JSON", v)["status"], "failed")
        self.assertEqual(verify_text("只输出json", '{"ok":true}')["status"], "passed")
        self.assertEqual(verify_text("验证JSON：[1,2]", "ok")["status"], "passed")
        self.assertIsNone(verify_text("JSON 常用场景", "a"))
        self.assertIn("第 2 个", verify_text("比较差异\nA: xyz\nB: xaz", "")["detail"])
        self.assertIn(
            "一致", verify_text("比对\n原文：遐蝶\n修订版：遐蝶", "")["detail"]
        )
        self.assertIsNone(verify_text("比较", ""))
