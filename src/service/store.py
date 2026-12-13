import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.chat import MEMORY_QUESTIONS, Message
from src.importers.csv_statement import Statement, Transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    statement_id TEXT, statement TEXT
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS history_by_session ON history(session_id, id);
CREATE TABLE IF NOT EXISTS requests (
    session_id TEXT NOT NULL REFERENCES sessions(id), request_id TEXT NOT NULL,
    revision INTEGER NOT NULL, text_hash TEXT NOT NULL,
    attempt_id TEXT, lease_until TEXT, response TEXT, error_code TEXT,
    PRIMARY KEY (session_id, request_id)
);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    revision INTEGER NOT NULL, title TEXT NOT NULL, due_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, status TEXT NOT NULL, decided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_session
ON actions(session_id) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE REFERENCES actions(id),
    session_id TEXT NOT NULL REFERENCES sessions(id), title TEXT NOT NULL, due_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reminders_by_session ON reminders(session_id, due_at);
"""


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class ReminderProposal:
    title: str
    due_at: datetime


@dataclass(frozen=True)
class Attempt:
    session_id: str
    request_id: str
    attempt_id: str
    statement: Statement | None
    history: list[Message]
    earlier: list[str] = field(default_factory=list)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def encode_statement(statement: Statement) -> str:
    operations = []
    for transaction in statement.transactions:
        row = asdict(transaction)
        row["date"] = transaction.date.isoformat()
        row["amount"] = str(transaction.amount)
        operations.append(row)
    return json.dumps({"source": statement.source, "operations": operations}, ensure_ascii=False)


def decode_statement(value: str) -> Statement:
    data = json.loads(value)
    operations = []
    for row in data["operations"]:
        row["date"] = date.fromisoformat(row["date"])
        row["amount"] = Decimal(row["amount"])
        operations.append(Transaction(**row))
    return Statement(data["source"], tuple(operations))


def statement_summary(statement_id: str, statement: Statement) -> dict[str, Any]:
    return {
        "statement_id": statement_id,
        "source": statement.source,
        "date_from": statement.date_from.isoformat(),
        "date_to": statement.date_to.isoformat(),
        "operations": len(statement.transactions),
        "currencies": statement.currencies,
    }


def card(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "action_id": row["id"],
        "type": "create_reminder",
        "title": row["title"],
        "due_at": row["due_at"],
        "expires_at": row["expires_at"],
        "description": "Сервис сохранит напоминание. Подписка продолжит действовать.",
    }


class Store:
    def __init__(
        self, path: Path, clock: Callable[[], datetime], request_lease: timedelta,
    ) -> None:
        self.path = path
        self.clock = clock
        self.request_lease = request_lease
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def owned(db: sqlite3.Connection, session_id: str, client_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM sessions WHERE id = ? AND client_id = ?",
                         (session_id, client_id)).fetchone()
        if row is None:
            raise ServiceError(404, "SESSION_NOT_FOUND", "Сессия не найдена.")
        return row

    def check_owner(self, session_id: str, client_id: str) -> None:
        with self.connect() as db:
            self.owned(db, session_id, client_id)

    def create_session(self, client_id: str) -> str:
        session_id = uuid4().hex
        now = timestamp(self.clock())
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO sessions(id, client_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
                       (session_id, client_id, now, now))
        return session_id

    def state(self, session_id: str, client_id: str) -> dict[str, Any]:
        with self.transaction() as db:
            session = self.owned(db, session_id, client_id)
            history = db.execute("SELECT role, text FROM history WHERE session_id = ? ORDER BY id",
                                 (session_id,)).fetchall()
            pending = db.execute(
                "SELECT * FROM actions WHERE session_id = ? AND status = 'pending' AND expires_at > ?",
                (session_id, timestamp(self.clock())),
            ).fetchone()
        statement = decode_statement(session["statement"]) if session["statement"] else None
        return {
            "session_id": session_id,
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "statement": statement_summary(session["statement_id"], statement) if statement else None,
            "history": [dict(row) for row in history],
            "pending": card(pending) if pending else None,
        }

    def replace_statement(self, session_id: str, client_id: str, statement: Statement) -> dict[str, Any]:
        statement_id = uuid4().hex
        encoded = encode_statement(statement)
        with self.transaction(write=True) as db:
            self.owned(db, session_id, client_id)
            now = timestamp(self.clock())
            db.execute(
                "UPDATE sessions SET statement_id = ?, statement = ?, updated_at = ?, revision = revision + 1 "
                "WHERE id = ?", (statement_id, encoded, now, session_id),
            )
            db.execute("DELETE FROM history WHERE session_id = ?", (session_id,))
            db.execute("UPDATE actions SET status = 'superseded', decided_at = ? "
                       "WHERE session_id = ? AND status = 'pending'", (now, session_id))
            db.execute("UPDATE requests SET attempt_id = NULL, lease_until = NULL, response = NULL "
                       "WHERE session_id = ?", (session_id,))
        return statement_summary(statement_id, statement)

    def claim(
        self, session_id: str, client_id: str, request_id: str, text: str, history_limit: int,
    ) -> Attempt | dict[str, Any]:
        text_hash = sha256(text.encode()).hexdigest()
        attempt_id = uuid4().hex
        with self.transaction(write=True) as db:
            now = self.clock()
            session = self.owned(db, session_id, client_id)
            request = db.execute("SELECT * FROM requests WHERE session_id = ? AND request_id = ?",
                                 (session_id, request_id)).fetchone()
            if request:
                if request["revision"] != session["revision"]:
                    raise ServiceError(409, "STATEMENT_CHANGED", "Выписка сменилась. Укажите новый request_id.")
                if request["text_hash"] != text_hash:
                    raise ServiceError(409, "REQUEST_CONFLICT", "Этот request_id уже использован для другого текста.")
                if request["response"] is not None:
                    return json.loads(request["response"])

            db.execute("UPDATE requests SET attempt_id = NULL, lease_until = NULL "
                       "WHERE session_id = ? AND lease_until <= ?", (session_id, timestamp(now)))
            running = db.execute("SELECT 1 FROM requests WHERE session_id = ? AND attempt_id IS NOT NULL",
                                 (session_id,)).fetchone()
            if running:
                raise ServiceError(409, "REQUEST_IN_PROGRESS", "Сессия уже обрабатывает запрос.")

            db.execute(
                "INSERT INTO requests(session_id, request_id, revision, text_hash, attempt_id, lease_until) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_id, request_id) DO UPDATE "
                "SET attempt_id = excluded.attempt_id, lease_until = excluded.lease_until, error_code = NULL",
                (session_id, request_id, session["revision"], text_hash, attempt_id,
                 timestamp(now + self.request_lease)),
            )
            history = db.execute(
                "SELECT role, text FROM history WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, history_limit),
            ).fetchall()
            earlier = db.execute(
                "SELECT text FROM history WHERE session_id = ? AND role = 'user' ORDER BY id DESC LIMIT ? OFFSET ?",
                (session_id, MEMORY_QUESTIONS, history_limit // 2),
            ).fetchall()

        statement = decode_statement(session["statement"]) if session["statement"] else None
        return Attempt(session_id, request_id, attempt_id, statement,
                       [Message(row["role"], row["text"]) for row in reversed(history)],
                       [row["text"] for row in reversed(earlier)])

    def fail(self, attempt: Attempt, code: str) -> None:
        with self.transaction(write=True) as db:
            db.execute("UPDATE requests SET attempt_id = NULL, lease_until = NULL, error_code = ? "
                       "WHERE session_id = ? AND request_id = ? AND attempt_id = ?",
                       (code, attempt.session_id, attempt.request_id, attempt.attempt_id))

    def finish(
        self, attempt: Attempt, user_text: str, history_text: str, response: dict[str, Any],
        proposal: ReminderProposal | None,
    ) -> dict[str, Any]:
        with self.transaction(write=True) as db:
            now = self.clock()
            changed = db.execute(
                "UPDATE requests SET attempt_id = NULL, lease_until = NULL "
                "WHERE session_id = ? AND request_id = ? AND attempt_id = ? AND lease_until > ?",
                (attempt.session_id, attempt.request_id, attempt.attempt_id, timestamp(now)),
            ).rowcount
            if not changed:
                raise ServiceError(409, "STALE_REQUEST", "Запрос устарел. Отправьте новое сообщение.")

            if proposal is not None:
                response["card"] = self.create_action(db, attempt.session_id, proposal, now)
            db.executemany("INSERT INTO history(session_id, role, text) VALUES (?, ?, ?)", [
                (attempt.session_id, "user", user_text),
                (attempt.session_id, "assistant", history_text),
            ])
            db.execute("UPDATE requests SET response = ? WHERE session_id = ? AND request_id = ?",
                       (json.dumps(response, ensure_ascii=False), attempt.session_id, attempt.request_id))
            db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (timestamp(now), attempt.session_id))
        return response

    @staticmethod
    def create_action(
        db: sqlite3.Connection, session_id: str, proposal: ReminderProposal, now: datetime,
    ) -> dict[str, Any]:
        if proposal.due_at <= now:
            raise ServiceError(409, "REMINDER_TIME_PASSED", "Укажите время напоминания в будущем.")
        db.execute("UPDATE actions SET status = 'expired', decided_at = ? "
                   "WHERE session_id = ? AND status = 'pending' AND expires_at <= ?",
                   (timestamp(now), session_id, timestamp(now)))
        pending = db.execute("SELECT 1 FROM actions WHERE session_id = ? AND status = 'pending'",
                             (session_id,)).fetchone()
        if pending:
            raise ServiceError(409, "ACTION_PENDING", "Сначала решите, что делать с текущей карточкой.")
        action_id = uuid4().hex
        expires_at = min(now + timedelta(minutes=10), proposal.due_at)
        db.execute(
            "INSERT INTO actions(id, session_id, revision, title, due_at, expires_at, status) "
            "SELECT ?, id, revision, ?, ?, ?, 'pending' FROM sessions WHERE id = ?",
            (action_id, proposal.title, timestamp(proposal.due_at), timestamp(expires_at), session_id),
        )
        return card(db.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone())

    def decide(self, session_id: str, client_id: str, action_id: str, decision: str) -> dict[str, str]:
        with self.transaction(write=True) as db:
            session = self.owned(db, session_id, client_id)
            action = db.execute("SELECT * FROM actions WHERE session_id = ? AND id = ?",
                                (session_id, action_id)).fetchone()
            if action is None:
                raise ServiceError(404, "ACTION_NOT_FOUND", "Карточка не найдена.")
            status = "confirmed" if decision == "confirm" else "cancelled"
            response = {"action_id": action_id, "status": status}
            if action["status"] == status:
                if status == "confirmed":
                    reminder = db.execute("SELECT id FROM reminders WHERE action_id = ?", (action_id,)).fetchone()
                    response["reminder_id"] = reminder["id"]
                return response
            if action["status"] != "pending" or action["revision"] != session["revision"]:
                raise ServiceError(409, "ACTION_CONFLICT", "По карточке уже принято решение или она устарела.")

            now = timestamp(self.clock())
            if action["expires_at"] <= now:
                raise ServiceError(409, "ACTION_EXPIRED", "Срок карточки истёк.")
            if status == "confirmed":
                reminder_id = uuid4().hex
                db.execute("INSERT INTO reminders(id, action_id, session_id, title, due_at) VALUES (?, ?, ?, ?, ?)",
                           (reminder_id, action_id, session_id, action["title"], action["due_at"]))
                response["reminder_id"] = reminder_id
            db.execute("UPDATE actions SET status = ?, decided_at = ? WHERE id = ?", (status, now, action_id))
            db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
        return response

    def reminders(self, session_id: str, client_id: str) -> list[dict[str, str]]:
        with self.transaction() as db:
            self.owned(db, session_id, client_id)
            rows = db.execute(
                "SELECT id AS reminder_id, title, due_at FROM reminders WHERE session_id = ? ORDER BY due_at, id",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]
