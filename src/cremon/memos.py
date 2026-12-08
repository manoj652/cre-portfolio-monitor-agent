"""Watchlist memos and risk ratings (SQLite) with maker-checker.

The agent drafts a memo with a proposed grade; a named credit officer approves it, which is the only way a loan's
risk rating changes. Approval re-runs the analysis and refuses a stale or edited memo.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .audit import AuditLog
from .engine import Loan, Market, analyse, grade_rank

SCHEMA = """
CREATE TABLE IF NOT EXISTS memos (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, loan_id TEXT NOT NULL, grade TEXT NOT NULL, min_grade TEXT NOT NULL,
  body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', maker TEXT NOT NULL, checker TEXT, decided_at TEXT,
  content_hash TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS one_memo_per_loan_run ON memos(run_id, loan_id);
CREATE TABLE IF NOT EXISTS ratings (
  loan_id TEXT PRIMARY KEY, grade TEXT NOT NULL, memo_id TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at TEXT NOT NULL
);
"""
_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)


class MemoError(ValueError):
    pass


def chash(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, separators=(",", ":")).encode()).hexdigest()


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def create(self, run_id: str, loan_id: str, grade: str, min_grade: str, body: str, maker: str) -> str:
        n = self.db.execute("SELECT COUNT(*) FROM memos").fetchone()[0] + 1
        mid = f"WL-{n:05d}"
        with self.db:
            self.db.execute(
                "INSERT INTO memos (id, run_id, loan_id, grade, min_grade, body, maker, content_hash) VALUES (?,?,?,?,?,?,?,?)",
                (mid, run_id, loan_id, grade, min_grade, body, maker, chash(loan_id, grade, body)),
            )
        return mid

    def memo(self, mid: str) -> dict | None:
        r = self.db.execute("SELECT * FROM memos WHERE id=?", (mid,)).fetchone()
        return None if r is None else dict(r)

    def memos(self, run_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM memos", []
        if run_id:
            sql, args = sql + " WHERE run_id=?", [run_id]
        return [dict(r) for r in self.db.execute(sql + " ORDER BY id", args)]

    def rating(self, loan_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM ratings WHERE loan_id=?", (loan_id,)).fetchone()
        return None if r is None else dict(r)


def approve(store: Store, mid: str, checker: str, audit: AuditLog, loans: dict[str, Loan], mkt: Market, today) -> dict:
    m = store.memo(mid)
    if m is None:
        raise MemoError(f"unknown memo {mid}")
    if m["status"] != "pending":
        raise MemoError(f"{mid} is {m['status']}")
    who = (checker or "").strip()
    if not who or who.lower() == m["maker"].lower() or _MACHINE.search(who):
        raise MemoError("the approver must be a named credit officer other than the maker (four-eyes)")
    if chash(m["loan_id"], m["grade"], m["body"]) != m["content_hash"]:
        raise MemoError(f"{mid} was modified after it was drafted")
    fresh = analyse(loans[m["loan_id"]], mkt, today)
    if grade_rank(m["grade"]) < grade_rank(fresh.min_grade):
        raise MemoError(f"{mid} is stale: the rules now require at least {fresh.min_grade}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with store.db:
        store.db.execute("UPDATE memos SET status='approved', checker=?, decided_at=? WHERE id=?", (who, now, mid))
        store.db.execute("INSERT OR REPLACE INTO ratings VALUES (?,?,?,?,?)", (m["loan_id"], m["grade"], mid, who, now))
    audit.write(
        "approval",
        m["run_id"],
        memo=mid,
        loan=m["loan_id"],
        grade=m["grade"],
        checker=who,
        content_hash=m["content_hash"],
    )
    return store.rating(m["loan_id"])  # type: ignore[return-value]
