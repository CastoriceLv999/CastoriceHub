"""The tester is an untrusted data producer. Exercise real, offline Monty checks."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

from agent.local_code import PythonCode, sandbox_tool
from agent.team_checks import (
    contract,
    signature_hint,
    strip_checks,
    verify_output,
    with_tests,
)


def fixture(cases, question="Implement tally(items). Example: tally([2,5])."):
    raw = json.dumps({"function": "tally", "cases": cases})
    pair = contract(raw, question)
    return SimpleNamespace(question=question, lang="en-US", contract=pair)


class CaseParsing(TestCase):
    def test_shape_is_from_task_and_does_not_inject_user_strings(self):
        question = "实现函数 tally(names, repeat)，例如 tally(['IGNORE ME'], 2)。"
        hint = signature_hint(question)
        self.assertNotIn("IGNORE ME", hint)
        self.assertIn('[["text"],1]', hint)
        self.assertEqual(signature_hint("plain question"), "")
        cases = [
            {"args": v} for v in [["a", 2], [["a"], True], [["b"], 3], [["c"]], [[], 1]]
        ]
        pair = fixture(cases, question).contract
        self.assertEqual([x.args for x in pair.cases], [[["b"], 3], [[], 1]])

    def test_fences_excess_cases_dedup_and_redundant_wrapper(self):
        rows = [{"args": [[n]]} for n in [2, 2, 3, 5, 7, 11, 13, 17]]
        raw = json.dumps({"function": "tally", "cases": rows})
        pair = contract(
            "~~~json\n" + raw + "\n~~~", "Implement tally(x); print(tally(9))"
        )
        self.assertEqual([x.args for x in pair.cases], [[2], [3], [5], [7], [11], [13]])

    def test_malformed_row_is_not_fatal_and_missing_wrapper_is_unambiguous(self):
        raw = '{"function":"tally","cases":[{"args":[2,6]}, {"args":[[[]}, {"args":[[]]}]}'
        pair = contract(raw, "实现函数 tally(vals)，示例 tally([9])")
        self.assertEqual([x.args for x in pair.cases], [[[2, 6]], [[]]])

    def test_only_bounded_literals_targeting_the_requested_function(self):
        for value in [1e99, True, "4", {}, None, [1] * 21, [[[[[0]]]]]]:
            self.assertIsNone(fixture([{"args": [[value]]}]).contract)
        for arg in ["\u0000", "x" * 121, {"code": "print(8)"}, float("inf")]:
            self.assertIsNone(fixture([{"args": [[3]], "expected": arg}]).contract)
        for name in ["other", "eval", "tally() + print", "__import__", "f;exec", "if"]:
            raw = json.dumps({"function": name, "cases": [{"args": [[]]}]})
            self.assertIsNone(contract(raw, "Implement tally(items)."))
        self.assertIsNone(
            contract('{"function":"exec","cases":[{"args":[1]}]}', "exec(x)")
        )
        self.assertIsNone(contract(None, "plain"))

    def test_only_strip_generated_suffix(self):
        s = fixture([{"args": [[2, 5]]}])
        source = "message = '# Castorice: independent checks'\n# Castorice: independent checks\ndef tally(v): return sum(v)\nprint(tally([2, 5]))\n"
        submitted = with_tests(s.contract, dict(code=source))["code"]
        self.assertNotEqual(submitted, source)
        self.assertEqual(strip_checks(s.contract, submitted), source)
        self.assertEqual(strip_checks(s.contract, source), source)
        self.assertEqual(strip_checks(None, source), source)
        self.assertEqual(
            strip_checks(s.contract, submitted + "print('more')"),
            submitted + "print('more')",
        )
        other = fixture([{"args": [[4, 2]]}])
        self.assertEqual(strip_checks(other.contract, submitted), submitted)

    def test_unverified_cases_and_invalid_program(self):
        s = fixture([{"args": [[2, 5]]}])
        for code in ["print(7)", '"def tally(items): ..."', " " * 11930 + "\n"]:
            arg = {"code": code}
            self.assertEqual(with_tests(s.contract, arg), arg)
        out = {"status": "ok", "exit_code": 0, "stdout": "7\n"}
        bad = verify_output(s, out, "print(7)")
        self.assertIn("validation_error", bad)
        self.assertEqual(bad["exit_code"], 0)
        self.assertTrue(s.probe["missing"])
        self.assertNotIn("validation_error", out)
        long_code = "def tally(v): return sum(v)\n#" + " " * 11932
        self.assertEqual(with_tests(s.contract, {"code": long_code})["code"], long_code)
        self.assertEqual(verify_output(s, out, long_code), out)
        self.assertTrue(s.probe["missing"])

    def test_explicit_user_requirements_without_a_tester(self):
        good = {"status": "ok", "exit_code": 0, "stdout": "6\n"}
        extra = {**good, "stdout": "6\nAgain\n"}
        s = fixture([], "实现函数 tally(xs)，只输出一行。")
        self.assertIsNone(s.contract)
        self.assertIn("validation_error", verify_output(s, good, "print(6)"))
        s.question = "Print a single line of output."
        self.assertIn("validation_error", verify_output(s, extra, "print(6)"))
        for question in (
            "求 sum([1,2,3])",
            "运行 print(6)",
            "Compute max(xs)",
            "Read only.",
        ):
            s.question = question
            self.assertEqual(verify_output(s, extra, "print(6)"), extra)
        for question in (
            "代码原样，函数 tally(vals)，只打印一行",
            "Only run the function tally(items). Print a single line.",
            "仅运行函数 tally(vals)",
        ):
            s = fixture([{"args": [[2]]}], question)
            self.assertIsNone(s.contract)
            self.assertEqual(verify_output(s, extra, "print(6)"), extra)

    def test_incomplete_probe_never_fabricates_a_pass(self):
        s = fixture([{"args": [[1, 2]], "expected": 3}])
        code = with_tests(s.contract, {"code": "def tally(v): return sum(v)"})["code"]
        for raw in ["[]", "{'fake': 3}", "not data", "['spam()']", "[None]", "[3]"]:
            out = verify_output(s, {"status": "ok", "stdout": "", "result": raw}, code)
            self.assertTrue(s.probe["missing"])
            self.assertEqual(s.probe["checked"], 0)
            self.assertNotIn("result", out)


class CaseExecution(IsolatedAsyncioTestCase):
    async def run_check(self, s, source):
        args = with_tests(s.contract, dict(code=source))
        self.assertEqual(with_tests(s.contract, args), args)
        code = args["code"]
        out = await sandbox_tool().handler(
            SimpleNamespace(lang=s.lang, progress=None), PythonCode(code=code)
        )
        return code, verify_output(s, out, code)

    async def test_wrong_expected_is_local_evidence_not_assertion(self):
        s = fixture(
            [
                {"args": [[2]], "expected": 55555},
                {"args": [[]], "expected": 0},
                {"args": [[5, 3]]},
            ]
        )
        code, out = await self.run_check(
            s, "def tally(vals): return sum(vals)\nprint(tally([2,5]))"
        )
        self.assertNotIn("55555", code)
        self.assertNotIn("assert", code)
        self.assertNotIn("result", out)
        self.assertEqual(
            (out["exit_code"], out["stdout"], out["status"]), (0, "7\n", "ok")
        )
        self.assertEqual(
            s.probe, dict(checked=3, compared=2, conflicts=1, missing=False)
        )
        self.assertNotIn("validation_error", out)

    async def test_exceptions_and_prints_do_not_break_application_output(self):
        s = fixture([{"args": [[]]}, {"args": [[5]], "expected": 5}])
        _, out = await self.run_check(
            s, "def tally(v):\n    print(v)\n    return v[0]\nprint('visible')"
        )
        self.assertEqual(out["stdout"], "visible\n")
        self.assertEqual(out["exit_code"], 0)
        self.assertEqual(
            s.probe, dict(checked=1, compared=1, conflicts=0, missing=True)
        )

    async def test_tester_strings_are_literals_only(self):
        s = fixture(
            [{"args": ["'); print('INJECTED');#"], "expected": True}],
            "Implement tally(s). Example tally('a')",
        )
        _, out = await self.run_check(s, "def tally(v): return len(v)\nprint('only')")
        self.assertEqual(out["stdout"], "only\n")
        self.assertNotIn("result", out)
        self.assertEqual(s.probe["conflicts"], 1)

    async def test_real_stderr_and_validation_are_preserved(self):
        s = fixture([{"args": [[]]}], "Implement tally(v). Print a single line.")
        _, bad = await self.run_check(s, "def tally(v): return 1\nprint(1/0)")
        self.assertNotEqual(bad["exit_code"], 0)
        self.assertIn("ZeroDivisionError", bad["stderr"])
        self.assertNotIn("validation_error", bad)
        _, out = await self.run_check(s, "def tally(v): return 1\nprint(1)\nprint(2)")
        self.assertIn("validation_error", out)
        self.assertEqual((out["stdout"], out["exit_code"]), ("1\n2\n", 0))
