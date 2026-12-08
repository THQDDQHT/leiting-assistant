from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from pathlib import Path
from typing import Iterator
from uuid import uuid4


@dataclass
class SpendRecord:
    timestamp: str
    action_kind: str
    amount: int
    reason: str
    reservation_id: str = ""
    status: str = "confirmed"
    battle_id: str = ""


class SharedSpendLedger:
    """Durable per-run budget shared by the MCP process and its AgentServer."""

    def __init__(self, path: Path, budget: int) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS run (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    budget INTEGER NOT NULL,
                    battle_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS spend (
                    timestamp TEXT NOT NULL,
                    action_kind TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    reservation_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    battle_id TEXT NOT NULL
                );
            """)
            connection.execute("INSERT OR IGNORE INTO run (id, budget) VALUES (1, ?)", (budget,))
            self.budget = connection.execute("SELECT budget FROM run WHERE id = 1").fetchone()[0]

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=3)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def records(self) -> list[SpendRecord]:
        with self._connect() as connection:
            return [SpendRecord(*row) for row in connection.execute("SELECT * FROM spend ORDER BY rowid")]

    def reserve(self, record: SpendRecord, max_revives: int | None) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            total = connection.execute("SELECT COALESCE(SUM(amount), 0) FROM spend").fetchone()[0]
            if total + record.amount > self.budget:
                raise RuntimeError(f"钻石预算不足：本次 {record.amount}，剩余 {self.budget - total}")
            if connection.execute("SELECT 1 FROM spend WHERE status = 'pending'").fetchone():
                raise RuntimeError("上一笔扣钻待核实")
            if max_revives is not None:
                battle_id = self._battle_id(connection)
                if self._paid_revives(connection, battle_id) >= max_revives:
                    raise RuntimeError(f"本局已达 {max_revives} 次付费复活上限")
                record.battle_id = battle_id
            connection.execute("INSERT INTO spend VALUES (?, ?, ?, ?, ?, ?, ?)", astuple(record))

    @staticmethod
    def _battle_id(connection: sqlite3.Connection) -> str:
        battle_id = connection.execute("SELECT battle_id FROM run WHERE id = 1").fetchone()[0]
        if not battle_id:
            battle_id = uuid4().hex
            connection.execute("UPDATE run SET battle_id = ? WHERE id = 1", (battle_id,))
        return battle_id

    @staticmethod
    def _paid_revives(connection: sqlite3.Connection, battle_id: str) -> int:
        return connection.execute("SELECT COUNT(*) FROM spend WHERE battle_id = ?", (battle_id,)).fetchone()[0]

    def paid_revives(self) -> int:
        with self._connect() as connection:
            battle_id = connection.execute("SELECT battle_id FROM run WHERE id = 1").fetchone()[0]
            return self._paid_revives(connection, battle_id) if battle_id else 0

    def finish_battle(self) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE run SET battle_id = '' WHERE id = 1")

    def resolve(self, reservation_id: str, *, clicked: bool) -> None:
        with self._connect() as connection:
            if clicked:
                connection.execute("UPDATE spend SET status = 'confirmed' WHERE reservation_id = ?", (reservation_id,))
            else:
                connection.execute("DELETE FROM spend WHERE reservation_id = ? AND status = 'pending'", (reservation_id,))

    def pending_records(self) -> list[SpendRecord]:
        with self._connect() as connection:
            return [
                SpendRecord(*row)
                for row in connection.execute(
                    "SELECT * FROM spend WHERE status = 'pending' ORDER BY rowid"
                )
            ]

    def reconcile(self, reservation_id: str, actual_amount: int, reason: str | None = None) -> tuple[int, str] | None:
        actual = int(actual_amount)
        if actual < 0:
            raise ValueError(f"实扣金额不能为负数: {actual}")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT amount, status FROM spend WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                return None
            reserved_amount, status = int(row[0]), str(row[1])
            if actual > reserved_amount:
                raise ValueError(f"实扣金额 {actual} 超过预留金额 {reserved_amount}")
            if actual == 0:
                if status == "pending":
                    connection.execute(
                        "DELETE FROM spend WHERE reservation_id = ? AND status = 'pending'",
                        (reservation_id,),
                    )
                    return 0, "cancelled"
                return reserved_amount, status
            connection.execute(
                "UPDATE spend SET amount = ?, reason = COALESCE(?, reason), status = 'confirmed' "
                "WHERE reservation_id = ?",
                (actual, reason, reservation_id),
            )
            return actual, "confirmed"
