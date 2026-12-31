"""Host-side recovery for one approved write to an application with receipts.

Keep this database in a protected application directory. Use a separate
namespace for each application and account. Store opaque operation IDs and
immutable intent revisions, never form data, commands or credentials.
"""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path


def initialize(path: Path):
    """Provision once for a new queue. Never recreate a missing journal on resume."""
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE attempts (operation TEXT PRIMARY KEY, revision TEXT NOT NULL)")
        db.commit()


def _reserve(path, operation, revision):
    # A missing, corrupt, busy or unwritable journal must stop dispatch.
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
        db.execute("PRAGMA synchronous=FULL")
        with db:
            inserted = db.execute(
                "INSERT INTO attempts VALUES (?, ?) ON CONFLICT(operation) DO NOTHING",
                (operation, revision),
            ).rowcount
            saved, = db.execute("SELECT revision FROM attempts WHERE operation = ?", (operation,)).fetchone()
    if saved != revision:
        return "conflict"
    return "new" if inserted == 1 else "pending"


async def submit_once(path: Path, operation: str, revision: str, submit, lookup) -> str:
    """Call submit only on the first reservation. Always verify the business outcome.

    lookup(operation) must check the authoritative application record and
    return (operation, revision) only after checking the intended values.
    Missing, ambiguous or stale evidence requires review. Exceptions propagate.
    """
    if any(not isinstance(value, str) or not value.strip() for value in (operation, revision)):
        raise ValueError("operation and revision must be nonempty strings")
    state = await asyncio.to_thread(_reserve, path, operation, revision)
    if state == "conflict":
        return state
    if state == "new":
        await submit()
    receipt = await lookup(operation)
    return "confirmed" if receipt == (operation, revision) else "review"
