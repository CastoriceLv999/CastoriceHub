"""Agent turns in SQLite: every user message, answer, step, approval, citation and artifact.

`AgentLog.start_turn()` stores the user's message and an assistant message with status
`running`, and returns a `TurnRecord`. The API passes each protocol event of the turn to
`TurnRecord.record()`: steps, approvals, citations and artifacts are written as they happen;
the text, reasoning and usage when the turn ends. If the stream stops without `message.end`
(the window closed), `TurnRecord.close()` stores what arrived, with status `cancelled`.

Costs outside agent turns (document embeddings, chat-page messages, Studio images and videos) are
stored with `record_cost()`; `spent_since()` adds them to the turns' costs for the daily cap.

Background tasks (video generation) can outlive their turn. A task is *unsettled* while its stored
step does not show its outcome: it is still running at DashScope, or it finished after the turn
stopped waiting. `finish_task()` stores a late outcome in the step and the turn's artifacts.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from .database import Database

MAX_JSON = 64 * 1024
"""Step input and output above this size are stored shortened."""
TITLE_LENGTH = 60
FINAL_TASK_STATUSES = frozenset({'SUCCEEDED', 'FAILED', 'CANCELED', 'UNKNOWN'})
"""DashScope task states that never change again."""
_FINAL = "('SUCCEEDED', 'FAILED', 'CANCELED', 'UNKNOWN')"
_UNSETTLED = f"(t.status NOT IN {_FINAL} OR s.status IN ('running', 'cancelled'))"
"""SQL over a task `t` joined with its step `s`."""


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    data = json.dumps(value, ensure_ascii=False, default=str)
    if len(data) <= MAX_JSON:
        return data
    return json.dumps({'truncated': True, 'preview': data[:MAX_JSON]}, ensure_ascii=False)


def _load(data: str | None) -> Any:
    return json.loads(data) if data else None


def _task(row: Any) -> dict[str, Any]:
    task = dict(row)
    task['input'], task['result'] = _load(task['input']), _load(task['result'])
    return task


def _title(prompt: str) -> str:
    title = ' '.join(prompt.split())
    return title if len(title) <= TITLE_LENGTH else title[: TITLE_LENGTH - 1] + '…'


class AgentLog:
    def __init__(self, database: Database, *, clock: Callable[[], float] = time.time) -> None:
        self.database = database
        self._clock = clock

    # ------------------------------------------------------------ writing
    def start_turn(self, *, conversation_id: str, message_id: str, prompt: str, files: Sequence[str] = (),
                   model: str | None = None, md_receipt: tuple[str, str, str] | None = None) -> TurnRecord:
        now = self._clock()
        user_id = f'usr_{uuid.uuid4().hex}'
        with self.database.transaction() as db:
            if md_receipt is not None:
                db.execute('INSERT INTO md_requests (request_id, generation, fingerprint, message_id, created_at) '
                           'VALUES (?, ?, ?, ?, ?)', (*md_receipt, message_id, now))
            db.execute('INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?) '
                       'ON CONFLICT (id) DO UPDATE SET updated_at = excluded.updated_at',
                       (conversation_id, _title(prompt), now, now))
            db.execute("INSERT INTO messages (id, conversation_id, role, content, files, created_at, finished_at) "
                       "VALUES (?, ?, 'user', ?, ?, ?, ?)", (user_id, conversation_id, prompt, json.dumps(list(files)), now, now))
            db.execute("INSERT INTO messages (id, conversation_id, parent_id, role, status, model, created_at) "
                       "VALUES (?, ?, ?, 'assistant', 'running', ?, ?)", (message_id, conversation_id, user_id, model, now))
        return TurnRecord(self, conversation_id, message_id)

    def approval_decided(self, message_id: str, approval_id: str, approved: bool) -> None:
        with self.database.transaction() as db:
            db.execute("UPDATE approvals SET decision = ?, decided_at = ? WHERE message_id = ? AND id = ? AND decision = 'pending'",
                       ('approved' if approved else 'declined', self._clock(), message_id, approval_id))

    def save_task(self, task_id: str, kind: str, status: str, *, message_id: str | None = None, step_id: str | None = None,
                  input: Any = None, result: Any = None, error: str | None = None, lang: str | None = None) -> None:
        """Creates or updates a background task; fields left as None keep their stored value, and so
        does a final status."""
        now = self._clock()
        with self.database.transaction() as db:
            db.execute(
                'INSERT INTO tasks (id, kind, status, message_id, step_id, input, result, error, lang, created_at, updated_at) '
                "VALUES (?, ?, ?, (SELECT id FROM messages WHERE id = ?), ?, ?, ?, ?, COALESCE(?, 'zh-CN'), ?, ?) "
                f'ON CONFLICT (id) DO UPDATE SET status = CASE WHEN status IN {_FINAL} THEN status ELSE excluded.status END, '
                'updated_at = excluded.updated_at, result = COALESCE(excluded.result, result), error = COALESCE(excluded.error, error)',
                (task_id, kind, status, message_id, step_id, _dump(input) or '{}', _dump(result), error, lang, now, now))

    def record_cost(self, kind: str, amount: Decimal, *, model: str | None = None, currency: str = 'CNY',
                    reference: str | None = None) -> None:
        """Stores a cost outside the agent turns, such as kind 'embedding', 'chat', 'image' or 'video'.
        `reference` names it for `settle_cost()`."""
        with self.database.transaction() as db:
            db.execute('INSERT INTO costs (kind, model, amount, currency, reference, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                       (kind, model, float(amount), currency, reference, self._clock()))

    def settle_cost(self, reference: str, amount: Decimal) -> bool:
        """Replaces an estimate with what was actually spent, such as 0 for a video that failed. False if
        no cost has that reference."""
        with self.database.transaction() as db:
            return db.execute('UPDATE costs SET amount = ? WHERE reference = ?', (float(amount), reference)).rowcount > 0

    def close_interrupted_turns(self) -> int:
        """At startup: turns still marked running were cut off when the backend stopped. They are stored
        as cancelled, like a turn whose page went away. Returns how many."""
        now = self._clock()
        running = "SELECT id FROM messages WHERE role = 'assistant' AND status = 'running'"
        with self.database.transaction() as db:
            db.execute(f"UPDATE steps SET status = 'cancelled', finished_at = ? WHERE status = 'running' AND message_id IN ({running})",
                       (now,))
            db.execute(f"UPDATE approvals SET decision = 'expired', decided_at = ? WHERE decision = 'pending' AND message_id IN ({running})",
                       (now,))
            return db.execute("UPDATE messages SET status = 'cancelled', finished_at = ? WHERE role = 'assistant' AND status = 'running'",
                              (now,)).rowcount

    def finish_task(self, task_id: str, status: str, *, step_status: str, summary: str, result: Any = None,
                    error: str | None = None, output: Any = None, artifacts: Sequence[Mapping[str, str]] = ()) -> bool:
        """Stores the outcome of a task that ended after its turn stopped waiting: the task, its step and
        the step's artifacts ({'kind', 'uri', 'title'}). False if the turn is gone or the step already
        shows a result."""
        now = self._clock()
        with self.database.transaction() as db:
            db.execute('UPDATE tasks SET status = ?, result = COALESCE(?, result), error = COALESCE(?, error), updated_at = ? '
                       'WHERE id = ?', (status, _dump(result), error, now, task_id))
            step = db.execute('SELECT t.message_id, t.step_id, s.status FROM tasks t JOIN steps s '
                              'ON s.message_id = t.message_id AND s.id = t.step_id WHERE t.id = ?', (task_id,)).fetchone()
            if step is None or step['status'] == 'completed':
                return False
            message_id = step['message_id']
            taken = {row[0] for row in db.execute('SELECT id FROM artifacts WHERE message_id = ?', (message_id,))}
            artifact_ids = []
            for artifact in artifacts:
                number = len(taken) + 1
                while f'a{number}' in taken:
                    number += 1
                artifact_ids.append(f'a{number}')
                taken.add(f'a{number}')
                db.execute('INSERT INTO artifacts (message_id, id, kind, uri, title, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                           (message_id, f'a{number}', artifact['kind'], artifact['uri'], artifact.get('title', ''), now))
            db.execute("UPDATE steps SET status = ?, summary = ?, output = COALESCE(?, output), artifacts = ?, detail = '', "
                       "progress = CASE WHEN ? = 'completed' THEN 1 ELSE progress END, finished_at = ? WHERE message_id = ? AND id = ?",
                       (step_status, summary, _dump(output), json.dumps(artifact_ids), step_status, now, message_id, step['step_id']))
            db.execute('UPDATE conversations SET updated_at = ? WHERE id = (SELECT conversation_id FROM messages WHERE id = ?)',
                       (now, message_id))
        return True

    # ------------------------------------------------------------ reading
    def spent_since(self, since: float, currency: str = 'CNY') -> Decimal:
        """What was spent since `since` (a Unix time): the finished agent turns started since then, and
        the costs recorded with `record_cost()`."""
        row = self.database.query("SELECT (SELECT COALESCE(SUM(cost), 0) FROM messages "
                                  "WHERE role = 'assistant' AND cost IS NOT NULL AND created_at >= ? AND currency = ?) "
                                  "+ (SELECT COALESCE(SUM(amount), 0) FROM costs WHERE created_at >= ? AND currency = ?)",
                                  (since, currency, since, currency))[0]
        return Decimal(str(round(row[0], 6)))

    def task(self, task_id: str) -> dict[str, Any] | None:
        rows = self.database.query('SELECT * FROM tasks WHERE id = ?', (task_id,))
        return _task(rows[0]) if rows else None

    def unsettled_tasks(self, message_id: str | None = None) -> list[dict[str, Any]]:
        """Tasks whose stored step does not show their outcome yet, oldest first; only those of one turn
        when `message_id` is given. A running turn's tasks count too, so call this at startup or after
        the turn has ended. Tasks of deleted conversations are left out."""
        where, parameters = ('AND t.message_id = ?', (message_id,)) if message_id is not None else ('', ())
        rows = self.database.query('SELECT t.* FROM tasks t JOIN steps s ON s.message_id = t.message_id AND s.id = t.step_id '
                                   f'WHERE {_UNSETTLED} {where} ORDER BY t.created_at, t.rowid', parameters)
        return [_task(row) for row in rows]

    def message_tasks(self, message_id: str) -> list[dict[str, Any]]:
        """A turn's background tasks with what its steps show of them, for a page that lost the turn's
        stream. `done` is false while the task is unsettled."""
        rows = self.database.query(
            f'SELECT t.id, t.kind, t.status, t.step_id, t.error, s.status AS step_status, s.summary, s.artifacts, '
            f'(s.id IS NOT NULL AND {_UNSETTLED}) AS unsettled FROM tasks t '
            'LEFT JOIN steps s ON s.message_id = t.message_id AND s.id = t.step_id WHERE t.message_id = ? ORDER BY t.created_at, t.rowid',
            (message_id,))
        artifacts = {row['id']: dict(row) for row in self.database.query(
            'SELECT id, kind, uri, title FROM artifacts WHERE message_id = ?', (message_id,))}
        tasks = []
        for row in rows:
            task = dict(row)
            task['artifacts'] = [artifacts[item] for item in _load(task['artifacts']) or [] if item in artifacts]
            task['done'] = not task.pop('unsettled')
            tasks.append(task)
        return tasks

    def conversations(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        rows = self.database.query(
            'SELECT c.id, c.title, c.created_at, c.updated_at, COUNT(m.id) AS messages FROM conversations c '
            'LEFT JOIN messages m ON m.conversation_id = c.id GROUP BY c.id ORDER BY c.updated_at DESC LIMIT ? OFFSET ?',
            (limit, offset))
        return [dict(row) for row in rows]

    def conversation(self, conversation_id: str, *, message_id: str | None = None) -> dict[str, Any] | None:
        found = self.database.query('SELECT id, title, created_at, updated_at FROM conversations WHERE id = ?',
                                    (conversation_id,))
        if not found:
            return None
        where, params = 'conversation_id = ?', (conversation_id,)
        if message_id is not None:
            where += ' AND id = ?'
            params += (message_id,)
        messages = [self._message(row) for row in self.database.query(
            f'SELECT * FROM messages WHERE {where} ORDER BY created_at, rowid', params)]
        by_id = {message['id']: message for message in messages}
        inside = 'SELECT id FROM messages WHERE ' + where
        for row in self.database.query(f'SELECT * FROM steps WHERE message_id IN ({inside}) ORDER BY position', params):
            step = dict(row)
            for key in ('input', 'output', 'citations', 'artifacts'):
                step[key] = _load(step[key])
            by_id[step.pop('message_id')]['steps'].append(step)
        for table, order in (('approvals', 'requested_at, rowid'), ('citations', 'rowid'), ('artifacts', 'rowid')):
            for row in self.database.query(f'SELECT * FROM {table} WHERE message_id IN ({inside}) ORDER BY {order}',
                                           params):
                item = dict(row)
                by_id[item.pop('message_id')][table].append(item)
        return {**dict(found[0]), 'messages': messages}

    def delete_conversation(self, conversation_id: str) -> bool:
        """Deletes a conversation; its turns' costs move to the cost records, so the daily cap still counts them."""
        with self.database.transaction() as db:
            db.execute("INSERT INTO costs (kind, model, amount, currency, created_at) SELECT 'agent', model, cost, COALESCE(currency, 'CNY'), created_at "
                       "FROM messages WHERE conversation_id = ? AND role = 'assistant' AND cost > 0", (conversation_id,))
            return db.execute('DELETE FROM conversations WHERE id = ?', (conversation_id,)).rowcount > 0

    @staticmethod
    def _message(row: Any) -> dict[str, Any]:
        message = dict(row)
        message['files'] = _load(message['files']) or []
        message['skills'] = _load(message['skills']) or []
        message['tool_requests'] = _load(message['tool_requests']) or {}
        code, text = message.pop('error_code'), message.pop('error_message')
        message['error'] = {'code': code, 'message': text} if code else None
        return {**message, 'steps': [], 'approvals': [], 'citations': [], 'artifacts': []}


class TurnRecord:
    """Writes one turn's protocol events (agent/events.py) as they stream."""

    def __init__(self, log: AgentLog, conversation_id: str, message_id: str) -> None:
        self.conversation_id = conversation_id
        self.message_id = message_id
        self._log = log
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._usage: Mapping[str, Any] = {}
        self._error: tuple[str, str] | None = None
        self._steps = 0
        self._skills = None
        self._routing_id = None
        self._ended = False

    def record(self, event: Any) -> None:
        kind = event.type
        if kind == 'message.start':
            self._skills = event.skills
        elif kind == 'text.delta':
            self._text.append(event.text)
        elif kind == 'reasoning.delta':
            self._reasoning.append(event.text)
        elif kind == 'usage':
            self._usage = event.model_dump()
        elif kind == 'error':
            self._error = (event.code, event.message)
        elif kind == 'message.end':
            self._finish(event.status)
        elif kind in ('step.start', 'step.progress', 'step.end', 'approval.required', 'citation', 'artifact'):
            with self._log.database.transaction() as db:
                getattr(self, '_' + kind.replace('.', '_'))(db, event, self._log._clock())

    def close(self) -> None:
        """The stream ended. A turn that never reached `message.end` is stored as cancelled."""
        if not self._ended:
            self._finish('cancelled')

    def _step_start(self, db: Any, event: Any, now: float) -> None:
        self._steps += 1
        if event.tool == 'route_tools':
            self._routing_id = event.step_id
        db.execute('INSERT OR REPLACE INTO steps (message_id, id, position, tool, label, input, started_at) '
                   'VALUES (?, ?, ?, ?, ?, ?, ?)',
                   (self.message_id, event.step_id, self._steps, event.tool, event.label, _dump(event.input), now))

    def _step_progress(self, db: Any, event: Any, now: float) -> None:
        db.execute('UPDATE steps SET progress = ?, detail = ? WHERE message_id = ? AND id = ?',
                   (event.progress, event.detail, self.message_id, event.step_id))

    def _step_end(self, db: Any, event: Any, now: float) -> None:
        if event.step_id == self._routing_id and isinstance(event.output, dict):
            self._skills = event.output.get('skills')
            self._routing_id = None
        db.execute('UPDATE steps SET status = ?, summary = ?, citations = ?, artifacts = ?, input = COALESCE(?, input), '
                   'output = ?, progress = CASE WHEN ? = \'completed\' THEN 1 ELSE progress END, finished_at = ? '
                   'WHERE message_id = ? AND id = ?',
                   (event.status, event.summary, json.dumps(event.citations), json.dumps(event.artifacts),
                    _dump(event.input), _dump(event.output), event.status, now, self.message_id, event.step_id))
        # An approval nobody answered (it timed out, or the turn stopped) expires with its step.
        db.execute("UPDATE approvals SET decision = 'expired', decided_at = ? "
                   "WHERE message_id = ? AND step_id = ? AND decision = 'pending'", (now, self.message_id, event.step_id))

    def _approval_required(self, db: Any, event: Any, now: float) -> None:
        estimate = event.cost_estimate
        db.execute('INSERT OR REPLACE INTO approvals (message_id, id, step_id, tool, arguments_summary, cost_amount, '
                   'cost_currency, requested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                   (self.message_id, event.approval_id, event.step_id, event.tool, event.arguments_summary,
                    estimate.amount if estimate else None, estimate.currency if estimate else None, now))

    def _citation(self, db: Any, event: Any, now: float) -> None:
        db.execute('INSERT OR REPLACE INTO citations (message_id, id, source_type, title, url, file_id, page, quote) '
                   'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                   (self.message_id, event.id, event.source_type, event.title, event.url, event.file_id, event.page, event.quote))

    def _artifact(self, db: Any, event: Any, now: float) -> None:
        db.execute('INSERT OR REPLACE INTO artifacts (message_id, id, kind, uri, title, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                   (self.message_id, event.artifact_id, event.kind, event.uri, event.title, now))

    def _finish(self, status: str) -> None:
        self._ended = True
        usage, now = self._usage, self._log._clock()
        code, message = self._error or (None, None)
        with self._log.database.transaction() as db:
            db.execute(
                'UPDATE messages SET content = ?, reasoning = ?, status = ?, error_code = ?, error_message = ?, '
                'input_tokens = ?, output_tokens = ?, cache_read_tokens = ?, reasoning_tokens = ?, requests = ?, '
                'tool_requests = ?, cost = ?, currency = ?, skills = ?, finished_at = ? WHERE id = ?',
                (''.join(self._text), ''.join(self._reasoning), status, code, message,
                 usage.get('input_tokens', 0), usage.get('output_tokens', 0), usage.get('cache_read_tokens', 0),
                 usage.get('reasoning_tokens', 0), usage.get('requests', 0), json.dumps(usage.get('tool_requests') or {}),
                 usage.get('cost'), usage.get('currency'), _dump(self._skills), now, self.message_id))
            db.execute("UPDATE steps SET status = 'cancelled', finished_at = ? WHERE message_id = ? AND status = 'running'",
                       (now, self.message_id))
            db.execute("UPDATE approvals SET decision = 'expired', decided_at = ? WHERE message_id = ? AND decision = 'pending'",
                       (now, self.message_id))
            db.execute('UPDATE conversations SET updated_at = ? WHERE id = ?', (now, self.conversation_id))
