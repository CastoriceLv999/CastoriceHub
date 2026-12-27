"""Small, local scheduler statistics. No prompt, code, identity or credential fields.

Each handle belongs to a single admitted turn. The transport owns pairing,
grants and cancellation. A hint only shapes work inside that turn's limits.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

_POLICY = "adaptive-2"
_CATEGORIES = frozenset(
    "analysis independent distributed reconcile coding sandbox host project quick math json text".split()
)
_MAX_BUCKETS = 256
_MAX_OPT_OUTS = 2048
_MAX_BYTES = 256 * 1024
_MIN_SAMPLES = 3
_LOCK = threading.RLock()


@dataclass(frozen=True)
class Hint:
    samples: int
    strategy: str
    concurrency: int
    max_calls: int
    max_tokens: int
    initial_calls: int
    initial_tokens: int


class _Totals(NamedTuple):
    samples: int = 0
    successes: int = 0
    calls: int = 0
    tokens: int = 0
    elapsed_ms: int = 0
    revisions: int = 0
    conflicts: int = 0

    def plus(self, other):
        return _Totals(*(a + b for a, b in zip(self, other)))


class _Ticket:
    """Revoked on clear and opt-in changes, even for already running tasks."""


def _digest(*parts):
    return hashlib.blake2b(
        json.dumps(parts, separators=(",", ":")).encode("ascii"), digest_size=16
    ).hexdigest()


def _model_key(route, policy):
    # Read exactly these fields. Never hash the full configuration, connection
    # record, key, credentials or URL query even if their values seem opaque.
    def field(key):
        v = route.get(key)
        return str(v) if type(v) in (str, int) else ""

    provider, model = field("provider"), field("model")
    if not provider or not model:
        return ""
    try:
        url = urlsplit(field("base_url"))
        origin = (url.scheme, url.hostname, url.port, url.path.rstrip("/"))
    except ValueError:
        return ""
    return _digest(
        provider,
        model,
        field("model_version"),
        field("model_revision"),
        field("version"),
        field("mode"),
        origin,
        policy,
    )


def _parse_totals(values):
    if not isinstance(values, list) or len(values) != len(_Totals._fields):
        raise ValueError("bad totals")
    if any(type(v) is not int or not 0 <= v <= 10**13 for v in values):
        raise ValueError("bad counter")
    t = _Totals(*values)
    n = t.samples
    if (
        n > 1_000_000
        or t.successes > n
        or not n <= t.calls <= 12 * n
        or t.tokens > 262144 * n
        or t.elapsed_ms > 3_600_000 * n
        or t.revisions > 64 * n
        or t.conflicts > n
    ):
        raise ValueError("inconsistent totals")
    return t


class _Store:
    def __init__(self, path):
        self.path = path
        self.nonce = secrets.token_hex(16)
        self.disabled = set()
        self.cells = {}
        self.live = weakref.WeakValueDictionary()
        if path is None:
            return
        try:
            with path.open("rb") as f:
                data = f.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise ValueError("size")
            obj = json.loads(data)
            if not isinstance(obj, dict) or obj.get("v") != 1:
                raise ValueError("schema")
            salt, off, cells = obj["salt"], obj["off"], obj["cells"]
            if (
                not re.fullmatch("[a-f0-9]{32}", salt)
                or not isinstance(off, list)
                or len(off) > _MAX_OPT_OUTS
            ):
                raise ValueError("header")
            if not all(re.fullmatch("[a-f0-9]{32}", k) for k in off):
                raise ValueError("opt-outs")
            if not isinstance(cells, dict) or len(cells) > _MAX_BUCKETS:
                raise ValueError("size")
            self.nonce, self.disabled = salt, set(off)
            clean = {}
            for key, lanes in cells.items():
                if (
                    not re.fullmatch("[a-f0-9]{64}", key)
                    or not isinstance(lanes, list)
                    or len(lanes) != 2
                ):
                    raise ValueError("bucket")
                clean[key] = [_parse_totals(row) for row in lanes]
            self.cells = clean
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, ValueError, RecursionError, OSError):
            # A malformed file may have contained an opt-out. Do not silently
            # overwrite it, load private data or persist fresh history over it.
            self.path = None

    def save(self):
        if self.path is None:
            return
        tmp = None
        try:
            data = {
                "v": 1,
                "salt": self.nonce,
                "off": sorted(self.disabled),
                "cells": self.cells,
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                tmp = Path(f.name)
                f.write(json.dumps(data, separators=(",", ":")).encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            tmp = None
        except OSError:
            # Keep the in-memory state authoritative when storage is unavailable.
            self.path = None
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


# A service can have several routers. Keep one locked store for a shared
# data directory and let discarded test/application instances be collected.
_STORES = weakref.WeakValueDictionary()


class TeamMemory:
    def __init__(self, root=None, *, policy_version=_POLICY):
        self._policy = policy_version
        path = (
            (Path(root).absolute() / "team-memory.json") if root is not None else None
        )
        with _LOCK:
            state = _STORES.get(path) if path else None
            if state is None:
                state = _Store(path)
                if path:
                    _STORES[path] = state
            self._store = state

    def bind(self, client_id, pairing_id, route):
        state = self._store
        with _LOCK:
            valid = all(type(v) is str and v.strip() for v in (client_id, pairing_id))
            owner = _digest(state.nonce, client_id, pairing_id) if valid else ""
            ticket = state.live.setdefault(owner, _Ticket())
            return BoundMemory(state, owner, _model_key(route, self._policy), ticket)


def _recommend(rows, concurrency, max_calls, max_tokens):
    a, b = rows
    t = a.plus(b)
    n = t.samples
    strategy, initial_calls, initial_tokens = "default", max_calls, max_tokens
    if n >= _MIN_SAMPLES:
        # Different lane counts are compared only with enough observations
        # on each side, including time spent on unsuccessful turns.
        if (
            min(a.samples, b.samples) >= _MIN_SAMPLES
            and a.successes
            and a.elapsed_ms
            and b.elapsed_ms
        ):
            if 10 * a.elapsed_ms * b.successes < 9 * b.elapsed_ms * a.successes:
                concurrency = 1
        if t.conflicts or 5 * t.successes < 4 * n:
            strategy = "verify"
        elif t.calls <= 4 * n and t.revisions <= n:
            strategy = "compact"
            initial_calls = min(max_calls, 4)

        elif concurrency >= 2 and b.successes >= _MIN_SAMPLES:
            strategy = "parallel"
        # Soft targets reflect observed output, with extra room for validation.
        reserve = (4 if strategy == "verify" else 3) * t.tokens
        initial_tokens = min(max_tokens, max(128, (reserve + 2 * n - 1) // (2 * n)))
    return Hint(
        n, strategy, concurrency, max_calls, max_tokens, initial_calls, initial_tokens
    )


class BoundMemory:
    def __init__(self, store, owner, model, ticket):
        self._store, self._owner, self._model, self._ticket = (
            store,
            owner,
            model,
            ticket,
        )

    def _enabled(self):
        return bool(self._owner and self._owner not in self._store.disabled)

    def status(self):
        with _LOCK:
            s = self._store
            samples = sum(
                a.samples + b.samples
                for k, (a, b) in s.cells.items()
                if self._owner and k.startswith(self._owner)
            )
            return dict(
                enabled=self._enabled(), samples=samples, persistent=s.path is not None
            )

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        with _LOCK:
            s = self._store
            if self._owner and enabled != self._enabled():
                if enabled:
                    s.disabled.discard(self._owner)
                else:
                    # Never evict another pairing's preference or imply this
                    # one was saved. A full store only blocks NEW opt-outs.
                    if len(s.disabled) >= _MAX_OPT_OUTS:
                        from fastapi import HTTPException

                        raise HTTPException(409, detail={"code": "team_memory_limit"})
                    s.disabled.add(self._owner)
                s.live.pop(self._owner, None)
                s.save()
            return self.status()

    def clear(self):
        with _LOCK:
            s = self._store
            if self._owner:
                s.cells = {
                    k: v for k, v in s.cells.items() if not k.startswith(self._owner)
                }
                s.live.pop(self._owner, None)
                s.save()
            return self.status()

    def _key(self, category):
        if (
            not self._enabled()
            or not self._model
            or type(category) is not str
            or category not in _CATEGORIES
            or self._store.live.get(self._owner) is not self._ticket
        ):
            return ""
        return self._owner + _digest(self._owner, self._model, category)

    def suggest(self, category, *, concurrency, max_calls, max_tokens):
        with _LOCK:
            rows = self._store.cells.get(self._key(category), (_Totals(), _Totals()))
            return _recommend(rows, concurrency, max_calls, max_tokens)

    def record(
        self,
        category,
        *,
        status,
        calls,
        output_tokens,
        elapsed_ms,
        contributors,
        revisions=0,
        concurrency=1,
        conflicts=0,
    ):
        # No auth or user-control decision becomes a training signal.
        if type(status) is not str or status not in (
            "completed",
            "failed",
            "incomplete",
            "budget_exceeded",
        ):
            return False
        if any(
            type(v) is not int or not 0 <= v <= limit
            for v, limit in (
                (calls, 12),
                (output_tokens, 262144),
                (contributors, 4),
                (revisions, 64),
                (concurrency, 2),
            )
        ):
            return False
        if not calls or not concurrency or status == "completed" and contributors < 2:
            return False
        if type(elapsed_ms) not in (float, int) or not 0 <= elapsed_ms <= 3_600_000:
            return False
        if type(conflicts) not in (int, bool) or conflicts < 0:
            return False
        trial = _Totals(
            1,
            int(status == "completed" and contributors >= 2 and not conflicts),
            calls,
            output_tokens,
            round(elapsed_ms),
            revisions,
            int(bool(conflicts)),
        )
        with _LOCK:
            s = self._store
            key = self._key(category)
            if not key:
                return False
            rows = s.cells.pop(key, [_Totals(), _Totals()])
            i = concurrency - 1
            if rows[i].samples >= 1_000_000:
                rows[i] = _Totals()
            rows[i] = rows[i].plus(trial)
            s.cells[key] = rows
            if len(s.cells) > _MAX_BUCKETS:
                del s.cells[next(iter(s.cells))]
            s.save()
        return True
