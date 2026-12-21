"""Local storage in SQLite.

- `database`: the connection and the numbered schema migrations.
- `agent_log`: agent conversations, messages, steps, approvals, citations, artifacts and
  background tasks, written while a turn streams.

The database is `castorice.db` in the data folder (CASTORICE_DATA_DIR). Uses only the
standard library's sqlite3.
"""
from .agent_log import FINAL_TASK_STATUSES, AgentLog, TurnRecord
from .database import MIGRATIONS, Database

__all__ = ['FINAL_TASK_STATUSES', 'MIGRATIONS', 'AgentLog', 'Database', 'TurnRecord']
