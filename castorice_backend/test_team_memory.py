"""Team statistics are private to a pairing and never grant capabilities."""

import gc
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent.team_memory import TeamMemory

_ROUTE = dict(
    provider="vendor-private",
    model="private-name",
    model_version="model-rev-a",
    mode="cloud",
    base_url="https://user:secret@provider.invalid/v1?key=secret",
    api_key="must-never-be-read",
)
_LIMITS = dict(concurrency=2, max_calls=8, max_tokens=8192)
_RUN = dict(
    status="completed",
    calls=4,
    output_tokens=800,
    elapsed_ms=300,
    contributors=2,
    revisions=1,
    concurrency=2,
)


def bind(memory, *, client="test-app", pair="link-one", **route):
    return memory.bind(client, pair, {**_ROUTE, **route})


def learn(memo, n=3, category="analysis", **kw):
    for _ in range(n):
        if not memo.record(category, **{**_RUN, **kw}):
            raise AssertionError("valid sample rejected")


def hint(memo, category="analysis", **kw):
    return memo.suggest(category, **{**_LIMITS, **kw})


class TeamExperience(unittest.TestCase):
    def test_no_raw_provenance_or_configuration_leakage(self):
        class RestrictedRoute(dict):
            def get(self, k, default=None):
                if k in ("api_key", "account", "prompt", "path", "connection"):
                    raise AssertionError("unexpected configuration access")
                return super().get(k, default)

            def items(self):
                raise AssertionError("must use a field allowlist")

        with tempfile.TemporaryDirectory() as d:
            store = TeamMemory(Path(d), policy_version="new-policy")
            route = RestrictedRoute(
                **_ROUTE,
                account="fake-user",
                path="D:/personal",
                prompt="confidential sentence",
            )
            memo = store.bind("app-private", "pair-private", route)
            learn(memo)
            self.assertTrue(memo.status()["persistent"])
            path = Path(d) / "team-memory.json"
            raw = path.read_text("ascii")
            obj = json.loads(raw)
            self.assertEqual(set(obj), {"v", "salt", "off", "cells"})
            self.assertEqual(len(obj["cells"]), 1)
            self.assertTrue(
                all(
                    type(n) is int
                    for row in next(iter(obj["cells"].values()))
                    for n in row
                )
            )
            for forbidden in (
                "fake-user",
                "D:/personal",
                "confidential",
                "secret",
                "app-private",
                "pair-private",
                "analysis",
                "model-rev-a",
                "private-name",
                "new-policy",
                "vendor-private",
                "provider.invalid",
                "must-never-be-read",
            ):
                self.assertNotIn(forbidden, raw)
            self.assertNotIn("secret", repr(vars(memo)))
            self.assertFalse(memo.record("arbitrary task text", **_RUN))
            self.assertEqual(path.read_text("ascii"), raw)

    def test_application_pair_model_version_route_policy_category_are_independent(self):
        with tempfile.TemporaryDirectory() as d:
            mem = TeamMemory(d)
            m = bind(mem)
            learn(m)
            for other in (
                bind(mem, client="other-client"),
                bind(mem, pair="other-link"),
                bind(mem, model="other-model"),
                bind(mem, provider="other"),
                bind(mem, model_version="rev-b"),
                bind(mem, version=4),
                bind(mem, mode="local"),
                bind(mem, base_url="https://other.invalid/v1"),
                bind(TeamMemory(d, policy_version="future")),
            ):
                self.assertEqual(hint(other).samples, 0)
            self.assertEqual(hint(m, "reconcile").samples, 0)
            peer = bind(
                mem,
                api_key="rotated",
                base_url="https://provider.invalid/v1/?token=rotated",
            )
            self.assertEqual(hint(peer).samples, 3)
            self.assertEqual(hint(bind(TeamMemory())).samples, 0)

    def test_tiny_histories_and_denials_do_not_influence_planning(self):
        m = bind(TeamMemory())
        for kw in (
            {"status": "cancelled"},
            {"status": "declined"},
            {"status": "denied"},
            {"status": "unverified"},
            {"status": "session-private"},
            {"calls": 0},
            {"calls": 99},
            {"calls": True},
            {"contributors": 1},
            {"contributors": True},
            {"elapsed_ms": float("nan")},
            {"elapsed_ms": "sensitive"},
            {"concurrency": 3},
            {"output_tokens": -1},
            {"conflicts": "private"},
            {"revisions": 2.4},
        ):
            self.assertFalse(m.record("analysis", **{**_RUN, **kw}))
        self.assertEqual(m.status()["samples"], 0)
        learn(m, n=2)
        self.assertEqual(hint(m).strategy, "default")
        self.assertEqual(hint(m).initial_calls, 8)
        self.assertEqual(hint(m).initial_tokens, 8192)
        learn(m, n=1)
        suggestion = hint(m)
        self.assertEqual(suggestion.strategy, "compact")
        self.assertEqual((suggestion.max_calls, suggestion.max_tokens), (8, 8192))
        self.assertLess(suggestion.initial_calls, 8)
        self.assertLess(suggestion.initial_tokens, 8192)
        learn(m, category="math", output_tokens=12)
        self.assertEqual(hint(m, "math").initial_tokens, 128)
        self.assertFalse(hasattr(suggestion, "mode"))
        self.assertFalse(hasattr(suggestion, "tools"))

    def test_conflicts_failures_and_relative_performance(self):
        m = bind(TeamMemory())
        learn(m, category="project", calls=6, conflicts=1)
        learn(m, category="sandbox", status="incomplete", contributors=0)
        for category in ("project", "sandbox"):
            self.assertEqual(hint(m, category).strategy, "verify")
        learn(m, calls=6)
        self.assertEqual(hint(m).strategy, "parallel")
        learn(m, n=2, concurrency=1, elapsed_ms=100)
        self.assertEqual(hint(m).concurrency, 2)
        learn(m, n=1, concurrency=1, elapsed_ms=100)
        self.assertEqual(hint(m).concurrency, 1)
        for category in ("analysis", "project", "coding", "sandbox"):
            h = hint(m, category, concurrency=1, max_calls=4, max_tokens=2048)
            self.assertLessEqual(h.concurrency, 1)
            self.assertLessEqual(h.initial_calls, 4)
            self.assertLessEqual(h.initial_tokens, 2048)

    def test_preferences_survive_reload_and_clear_revokes_only_old_work(self):
        with tempfile.TemporaryDirectory() as d:

            def seed():
                mem = TeamMemory(Path(d))
                m = bind(mem)
                learn(m)
                learn(bind(mem, model="else"), category="json")
                learn(bind(mem, pair="two"), category="math")
                self.assertFalse(m.set_enabled(False)["enabled"])
                self.assertFalse(m.record("analysis", **_RUN))

            seed()
            gc.collect()
            mem = TeamMemory(Path(d))
            prior = bind(mem)
            self.assertEqual(
                prior.status(), dict(enabled=False, persistent=True, samples=6)
            )
            self.assertFalse(bind(mem, model="else").status()["enabled"])
            self.assertEqual(hint(prior).samples, 0)
            self.assertTrue(prior.set_enabled(True)["enabled"])
            self.assertFalse(prior.record("analysis", **_RUN))
            current = bind(mem)
            self.assertEqual(hint(current).samples, 3)
            self.assertEqual(current.clear()["samples"], 0)
            self.assertFalse(current.record("analysis", **_RUN))
            self.assertEqual(hint(bind(mem)).samples, 0)
            self.assertEqual(hint(bind(mem, pair="two"), "math").samples, 3)
            learn(bind(mem), n=1)
            self.assertEqual(current.status()["samples"], 1)
            with self.assertRaises(ValueError):
                current.set_enabled("True")

    def test_completed_with_unresolved_conflicts_is_not_counted_as_success(self):
        with tempfile.TemporaryDirectory() as d:
            m = bind(TeamMemory(d))
            learn(m, n=1, conflicts=1)
            learn(m, n=1, status="incomplete")
            learn(m, n=1)
            data = json.loads((Path(d) / "team-memory.json").read_bytes())
            lane = next(iter(data["cells"].values()))[1]
            self.assertEqual(lane[:2], [3, 1])
            self.assertEqual(hint(m).strategy, "verify")

    def test_concurrent_finishes_are_atomic_across_service_objects(self):
        with tempfile.TemporaryDirectory() as d:
            mem = TeamMemory(d)
            other = TeamMemory(Path(d))
            path = Path(d) / "team-memory.json"

            def finish(i):
                return bind(mem if i % 2 else other).record("distributed", **_RUN)

            with ThreadPoolExecutor(max_workers=6) as pool:
                self.assertTrue(all(pool.map(finish, range(20))))
            self.assertEqual(hint(bind(other), "distributed").samples, 20)
            self.assertEqual(list(Path(d).iterdir()), [path])
            obj = json.loads(path.read_bytes())
            counters = next(iter(obj["cells"].values()))
            self.assertEqual(sum(row[0] for row in counters), 20)

    def test_missing_route_does_not_create_shared_identity(self):
        store = TeamMemory()
        for c, p, r in (
            ("", "known", _ROUTE),
            ("app", "", _ROUTE),
            ("a", "b", {}),
            ("a", "b", {**_ROUTE, "base_url": "https://[malformed"}),
        ):
            m = store.bind(c, p, r)
            self.assertFalse(m.record("coding", **_RUN))
            self.assertEqual(hint(m, "coding").samples, 0)
        learn(bind(store))
        store.bind("", "", _ROUTE).clear()
        self.assertEqual(bind(store).status()["samples"], 3)

    def test_capacity_and_disabled_owner_are_independent(self):
        mem = TeamMemory()
        bind(mem, pair="blocked").set_enabled(False)
        with patch("agent.team_memory._MAX_BUCKETS", 4):
            for i in range(9):
                learn(bind(mem, model=f"m{i}"), n=1)
            self.assertEqual(bind(mem).status()["samples"], 4)
            self.assertEqual(hint(bind(mem, model="m0")).samples, 0)
            self.assertEqual(hint(bind(mem, model="m8")).samples, 1)
            self.assertFalse(bind(mem, pair="blocked").status()["enabled"])

    def test_full_opt_out_list_never_changes_a_different_pairing(self):
        from fastapi import HTTPException

        with (
            tempfile.TemporaryDirectory() as d,
            patch("agent.team_memory._MAX_OPT_OUTS", 2),
        ):
            mem = TeamMemory(d)
            a, b, c = (bind(mem, pair=p) for p in ("one", "two", "three"))
            self.assertFalse(a.set_enabled(False)["enabled"])
            self.assertFalse(b.set_enabled(False)["enabled"])
            before = (Path(d) / "team-memory.json").read_bytes()
            self.assertFalse(a.set_enabled(False)["enabled"])
            self.assertTrue(c.status()["enabled"])
            with self.assertRaises(HTTPException) as exc:
                c.set_enabled(False)
            self.assertEqual(exc.exception.status_code, 409)
            self.assertEqual(exc.exception.detail, {"code": "team_memory_limit"})
            self.assertEqual((Path(d) / "team-memory.json").read_bytes(), before)
            learn(c)
            self.assertFalse(a.status()["enabled"])
            self.assertFalse(b.status()["enabled"])
            self.assertTrue(c.status()["enabled"])
            self.assertTrue(b.set_enabled(True)["enabled"])
            self.assertFalse(c.set_enabled(False)["enabled"])
            self.assertFalse(a.status()["enabled"])
            self.assertTrue(b.status()["enabled"])
            self.assertFalse(c.status()["enabled"])

    def test_damaged_or_unwritable_store_keeps_running(self):
        for bad in (b"not JSON", b'{"v":1,"off":[]}', b"0" * 300000):
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "team-memory.json"
                path.write_bytes(bad)
                m = bind(TeamMemory(d))
                self.assertFalse(m.status()["persistent"])
                learn(m)
                self.assertEqual(hint(m).samples, 3)
                self.assertEqual(path.read_bytes(), bad)
        with tempfile.TemporaryDirectory() as d:
            m = bind(TeamMemory(d))
            learn(m, n=1)
            path = Path(d) / "team-memory.json"
            stable = path.read_bytes()
            with patch("agent.team_memory.os.replace", side_effect=PermissionError()):
                learn(m, n=2)
            self.assertFalse(m.status()["persistent"])
            self.assertEqual(hint(m).samples, 3)
            self.assertEqual(path.read_bytes(), stable)
            self.assertEqual(list(Path(d).iterdir()), [path])


class PairedExperience(unittest.TestCase):
    def test_local_controls_and_turn_accounting_are_scoped_by_auth(self):
        from test_shared_coding import PairedCodingTests
        from test_agent_engine import answer
        from test_host_protocol import stream

        case = PairedCodingTests("test_two_independent_applications")
        self.addCleanup(case.doCleanups)
        case.setUp()
        path = "/api/v1/host/team/memory"
        with case.server() as client:
            _, a = case.pair("test-one")
            _, b = case.pair("test-two")

            def state(auth):
                return client.get(path, headers=auth).raise_for_status().json()

            def control(auth, action):
                return (
                    client.post(path, headers=auth, json={"action": action})
                    .raise_for_status()
                    .json()
                )

            def turn():
                body = dict(
                    case.body(a, "What is 5 + 4?"), team={"version": 1, "mode": "on"}
                )
                case.fake.responses = [answer("9"), answer("9")]
                with client.stream(
                    "POST", "/api/v1/host/turns", headers=a, json=body
                ) as resp:
                    events = list(stream(resp.raise_for_status()))
                self.assertEqual(events[-1]["status"], "completed")
                return next(
                    e["output"]
                    for e in events
                    if isinstance(e.get("output"), dict)
                    and "initial_tokens" in e["output"]
                )

            self.assertEqual(case.caps(a)["dispatch"]["efficient_team"], 1)
            self.assertIn(client.get(path).status_code, (401, 403))
            self.assertIn(
                client.post(path, json={"action": "clear"}).status_code, (401, 403)
            )
            self.assertEqual(
                client.post(
                    path, headers=a, json={"action": "clear", "client_id": "test-two"}
                ).status_code,
                422,
            )
            self.assertEqual(
                client.post(
                    path, headers=a, json={"action": "unrecognized"}
                ).status_code,
                422,
            )
            self.assertEqual(state(a), dict(enabled=True, persistent=False, samples=0))
            for i in range(4):
                self.assertEqual(turn()["memory_samples"], i)
            self.assertEqual(state(a)["samples"], 4)
            self.assertEqual(state(b)["samples"], 0)
            self.assertFalse(control(a, "disable")["enabled"])
            with patch("agent.team_memory._MAX_OPT_OUTS", 1):
                rejected = client.post(path, headers=b, json={"action": "disable"})
                self.assertEqual(rejected.status_code, 409)
                self.assertEqual(rejected.json()["detail"]["code"], "team_memory_limit")
                self.assertFalse(state(a)["enabled"])
                self.assertTrue(state(b)["enabled"])
            self.assertEqual(turn()["memory_samples"], 0)
            self.assertEqual(state(a)["samples"], 4)
            self.assertEqual(
                control(a, "clear"), dict(enabled=False, persistent=False, samples=0)
            )
            self.assertTrue(control(a, "enable")["enabled"])
            self.assertEqual(control(b, "clear")["samples"], 0)
