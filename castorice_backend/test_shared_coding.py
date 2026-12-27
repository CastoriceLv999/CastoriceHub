"""Authenticated coding turns with temporary paired clients. All host executions here are doubles."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import test_app_dispatch as app
import test_md_bridge as md
from agent.coding import CodingRequest, CodingSession
from agent.engine import Turn
from agent.local_code import sandbox_tool
from agent.files import file_tools
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope
from test_host_protocol import stream


def options(mode="sandbox", lang="python", repairs=2, **kw):
    return dict(version=1, mode=mode, language=lang, max_repairs=repairs, **kw)


class CodingTurns(unittest.IsolatedAsyncioTestCase):
    async def run_program(self, programs, repairs=2, cloud=False, export=False):
        fake = FakeDashScope(
            *[call(str(i), {"code": code}, "run_python") for i, code in enumerate(programs)], answer("done")
        )
        turn = Turn(
            fake.model(),
            "run the example",
            tools=[sandbox_tool()],
            cloud_results=cloud,
            cloud_guard=lambda: True,
            cloud_destination="test",
        )
        turn.coding = CodingSession(CodingRequest(**options(repairs=repairs)))

        def decide(event):
            if event.type == "approval.required":
                self.assertEqual(event.tool, "cloud_export")
                turn.decide(event.approval_id, export)

        return await collect(turn, decide), fake

    async def test_two_repairs_preserve_receipts(self):
        events, fake = await self.run_program(["1/0", "2/0", "print(6*7)"])
        steps = of(events, "step.end")
        self.assertEqual([step.status for step in steps], ["failed", "failed", "completed"])
        self.assertIn("ZeroDivisionError", str(fake.requests[1]))
        self.assertIn("42", steps[-1].output["stdout"])
        self.assertEqual(len(fake.requests), 3)
        self.assertTrue(any("stdout · 42" in e.detail for e in of(events, "step.progress")))
        self.assertIn("3", of(events, "text.delta")[-1].text)
        self.assertEqual(steps[-1].input["code"], "print(6*7)")

    async def test_budget_and_refused_export(self):
        for params in [dict(repairs=0), dict(cloud=True)]:
            events, fake = await self.run_program(["1/0", "print(42)"], **params)
            self.assertEqual(len(fake.requests), 1)
            self.assertEqual(len(of(events, "approval.required")), int("cloud" in params))
            self.assertEqual(of(events, "step.end")[-1].status, "failed")

    async def test_confirm_only_failed_diagnostic(self):
        events, fake = await self.run_program(["1/0", "print(42)"], cloud=True, export=True)
        self.assertEqual(len(of(events, "approval.required")), 1)
        self.assertIn("ZeroDivisionError", str(fake.requests[1]))
        self.assertEqual(of(events, "step.end")[-1].output["stdout"].strip(), "42")

    async def test_duplicate_program_never_executes(self):
        events, _ = await self.run_program(["1/0", "1/0", "print(42)"])
        executed = [s for s in of(events, "step.end") if s.output]
        self.assertEqual(len(executed), 1)


class PairedCodingTests(unittest.TestCase):
    server = app.DispatchTests.server
    start = app.DispatchTests.start
    pair = app.DispatchTests.pair
    review = app.DispatchTests.review
    discover = app.DispatchTests.discover
    body = app.DispatchTests.body
    caps = app.DispatchTests.caps
    send = app.DispatchTests.send

    def setUp(self):
        app.DispatchTests.setUp(self)
        self.enterContext(
            patch.object(md, "BUILTIN_TOOLS", [*md.BUILTIN_TOOLS, sandbox_tool(), *file_tools(lambda: ())])
        )
        self.enterContext(patch.object(md, "TURNS", "/api/v1/host/turns"))
        self.enterContext(patch.object(md, "CAPS", "/api/v1/host/capabilities"))

    def test_two_independent_applications(self):
        with self.server() as c:
            for name in ("castorice-md", "castorice-lab"):
                _, auth = self.pair(name, "run_python")
                caps = self.caps(auth)
                self.assertEqual(caps["dispatch"]["coding"], 1)
                body = dict(self.body(auth, "写代码，运行并检查"), tools=["run_python"], coding=options())
                self.fake.responses = [
                    call("broken", {"code": "1/0"}, "run_python"),
                    call("fixed", {"code": "print(7*6)"}, "run_python"),
                ]
                with c.stream("POST", md.TURNS, headers=auth, json=body) as response:
                    events = list(stream(response))
                steps = [e for e in events if e["type"] == "step.end"]
                self.assertEqual([s["status"] for s in steps], ["failed", "completed"], events)
                self.assertEqual(steps[-1]["output"]["stdout"].strip(), "42")
                self.assertEqual(c.post(md.TURNS, headers=auth, json=body).status_code, 409)

    def test_no_cross_app_or_inherited_code_permissions(self):
        with self.server() as c:
            _, auth = self.pair("castorice-lab", "run_python")
            _, other = self.pair("castorice-other")
            body = dict(self.body(other), tools=["run_python"], coding=options())
            self.assertEqual(c.post(md.TURNS, headers=other, json=body).status_code, 403)
            body = dict(self.body(auth), tools=["run_python"], coding=options())
            for extra in [
                dict(dispatch="auto"),
                dict(history_rounds=3),
                dict(tools=[]),
                dict(coding=options(lang="cpp")),
                dict(coding=options(repairs=3)),
                dict(coding=options(project_root="C:/extra")),
                dict(tools=["run_python", "web_search"]),
            ]:
                self.assertEqual(c.post(md.TURNS, headers=auth, json=body | extra).status_code, 422)
            self.assertEqual(c.post("/api/v1/md/turns", headers=auth, json=body).status_code, 403)

    def test_host_denial_terminates_session(self):
        with self.server():
            _, auth = self.pair("castorice-lab", "run_host_code")
            body = dict(self.body(auth, "运行一下"), tools=["run_host_code"], coding=options(mode="host"))
            self.fake.responses = [call("a", {"code": "print(42)"}, "run_host_code")]
            seen = []
            self.send(auth, body, lambda row, url: seen.append(row) or dict(approved=False))
            self.assertEqual(len(seen), 1)
            self.assertIn("print(42)", seen[0]["summary"])
            self.run.assert_not_awaited()

    @unittest.skipUnless(__import__("os").name == "nt", "Host projects require Windows")
    def test_authorized_project_and_one_turn_undo(self):
        folder = self.path.parent.resolve(strict=True) / "reviewed"
        folder.mkdir()
        with self.server() as c:
            _, denied = self.pair("castorice-stub", "run_host_code")
            _, auth = self.pair("castorice-lab", "run_host_code", "list_folder", "read_file")

            def request(who, prompt):
                return dict(
                    self.body(who, prompt),
                    tools=["run_host_code"],
                    coding=options("project", project_root=str(folder)),
                )

            self.assertEqual(c.post(md.TURNS, headers=denied, json=request(denied, "check")).status_code, 403)
            change = dict(path="math_demo.py", sha256="new", content="print(42)")
            self.fake.responses = [
                call("show", {"action": "list"}, "code_project_read"),
                call("patch", {"changes": [change]}, "code_project_patch"),
                answer("ok"),
            ]
            seen = []

            def approve(row, url):
                seen.append(row["tool"])
                if row["tool"] == "code_project_patch":
                    self.assertIn("print(42)", row["summary"])
                return dict(approved=True)

            first = self.send(auth, request(auth, "在项目中新增 math_demo.py"), approve)
            self.assertEqual(seen, ["code_project_read", "code_project_patch"], str(first)[-1270:])
            self.assertEqual((folder / "math_demo.py").read_text("utf8"), "print(42)")
            self.fake.responses = [call("undo", {}, "code_project_undo"), answer("ok")]
            self.send(auth, request(auth, "撤销本轮更改"), approve)
            self.assertEqual(seen[-2:], ["code_project_read", "code_project_undo"])
            self.assertFalse((folder / "math_demo.py").exists())

    def test_authorized_host_repair_requires_fresh_review(self):
        with self.server():
            _, auth = self.pair("castorice-lab", "run_host_code")
            self.run.side_effect = [
                dict(status="error", exit_code=1, stderr="NameError", stdout="", duration_ms=6),
                dict(status="ok", exit_code=0, stderr="", stdout="42", duration_ms=7),
            ]
            body = dict(self.body(auth, "run"), tools=["run_host_code"], coding=options("host"))
            self.fake.responses = [
                call("a", {"code": "print(total)"}, "run_host_code"),
                call("b", {"code": "print(6*7)"}, "run_host_code"),
            ]
            seen = []
            result = self.send(auth, body, lambda row, url: seen.append(row["summary"]) or dict(approved=True))
            self.assertEqual(len(seen), 2, str(result)[-1050:])
            self.assertIn("print(total)", seen[0])
            self.assertIn("print(6*7)", seen[1])
            self.assertEqual(self.run.await_count, 2)
