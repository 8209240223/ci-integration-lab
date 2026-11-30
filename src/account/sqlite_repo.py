"""真实账户仓储：SQLite 文件。

选 SQLite 而不是 Postgres，是因为本实验要在 GitHub Actions 上无 Docker 跑通；
换成 Postgres 只需要改这个文件的 SQL，仓储接口契约不变。

三个要点：
1. 「改余额」和「写流水」必须在同一个事务里，否则会出现扣了钱没记账。
2. 幂等键上建唯一索引，重复提交靠数据库约束挡住，而不是靠应用层先查后写
   （先查后写在并发下必然有竞态）。
3. 余额更新用 `WHERE balance_cents >= ?` 做条件更新，把「余额够不够」
   交给数据库在一条语句内判断，避免读到旧余额后算错。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from src.contracts import (
    Account,
    AccountExistsError,
    AccountFrozenError,
    AccountNotFoundError,
    IdempotencyConflictError,
    InsufficientBalanceError,
    LedgerEntry,
    Role,
    ValidationError,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    card_no        TEXT PRIMARY KEY,
    owner          TEXT NOT NULL,
    role           TEXT NOT NULL,
    balance_cents  INTEGER NOT NULL CHECK (balance_cents >= 0),
    status         TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS ledger (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no            TEXT NOT NULL REFERENCES accounts(card_no),
    kind               TEXT NOT NULL,
    gross_cents        INTEGER NOT NULL,
    amount_cents       INTEGER NOT NULL,
    merchant           TEXT NOT NULL DEFAULT '',
    payment_id         TEXT NOT NULL DEFAULT '',
    txn_id             TEXT NOT NULL DEFAULT '',
    idempotency_key    TEXT NOT NULL UNIQUE,
    balance_after_cents INTEGER NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_card ON ledger(card_no, id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SqliteAccountRepository:
    """实现 contracts.AccountRepository。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        # WAL + foreign_keys：前者让读写不互相阻塞，后者保证流水不会挂到不存在的卡上。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteAccountRepository":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 账户
    # ------------------------------------------------------------------
    def create_account(
        self,
        card_no: str,
        owner: str,
        role: Role,
        initial_cents: int = 0,
    ) -> Account:
        if not card_no or not card_no.strip():
            raise ValidationError("卡号不能为空")
        if initial_cents < 0:
            raise ValidationError(f"初始余额不能为负: {initial_cents}")

        try:
            with self._transaction():
                self._conn.execute(
                    "INSERT INTO accounts (card_no, owner, role, balance_cents, status)"
                    " VALUES (?, ?, ?, ?, 'active')",
                    (card_no, owner, Role(role).value, initial_cents),
                )
        except sqlite3.IntegrityError as exc:
            raise AccountExistsError(f"卡号已存在: {card_no}") from exc

        account = self.get_account(card_no)
        assert account is not None  # 刚插进去，不可能查不到
        return account

    def get_account(self, card_no: str) -> Account | None:
        row = self._conn.execute(
            "SELECT card_no, owner, role, balance_cents, status"
            " FROM accounts WHERE card_no = ?",
            (card_no,),
        ).fetchone()
        if row is None:
            return None
        return Account(
            card_no=row["card_no"],
            owner=row["owner"],
            role=Role(row["role"]),
            balance_cents=row["balance_cents"],
            status=row["status"],
        )

    def balance(self, card_no: str) -> int:
        account = self.get_account(card_no)
        if account is None:
            raise AccountNotFoundError(f"卡号不存在: {card_no}")
        return account.balance_cents

    # ------------------------------------------------------------------
    # 充值
    # ------------------------------------------------------------------
    def recharge(
        self,
        card_no: str,
        amount_cents: int,
        idempotency_key: str,
    ) -> LedgerEntry:
        if amount_cents <= 0:
            raise ValidationError(f"充值金额必须大于 0: {amount_cents}")
        if not idempotency_key:
            raise ValidationError("幂等键不能为空")

        existing = self.find_ledger(idempotency_key)
        if existing is not None:
            return existing

        with self._transaction():
            account = self._require_active(card_no)
            new_balance = account.balance_cents + amount_cents
            self._conn.execute(
                "UPDATE accounts SET balance_cents = ? WHERE card_no = ?",
                (new_balance, card_no),
            )
            entry = self._insert_ledger(
                card_no=card_no,
                kind="recharge",
                gross_cents=amount_cents,
                amount_cents=amount_cents,
                merchant="",
                payment_id="",
                txn_id="",
                idempotency_key=idempotency_key,
                balance_after=new_balance,
            )
        return entry

    # ------------------------------------------------------------------
    # 支付扣款
    # ------------------------------------------------------------------
    def charge(
        self,
        card_no: str,
        gross_cents: int,
        amount_cents: int,
        merchant: str,
        payment_id: str,
        txn_id: str,
        idempotency_key: str,
    ) -> LedgerEntry:
        if amount_cents <= 0:
            raise ValidationError(f"扣款金额必须大于 0: {amount_cents}")
        if not idempotency_key:
            raise ValidationError("幂等键不能为空")

        existing = self.find_ledger(idempotency_key)
        if existing is not None:
            return existing

        with self._transaction():
            self._require_active(card_no)
            # 条件更新：余额够才扣，一条语句内完成「判断 + 扣减」。
            cursor = self._conn.execute(
                "UPDATE accounts SET balance_cents = balance_cents - ?"
                " WHERE card_no = ? AND balance_cents >= ?",
                (amount_cents, card_no, amount_cents),
            )
            if cursor.rowcount == 0:
                # rowcount 为 0 有两种可能：卡不存在，或者余额不够。分开报错。
                current = self.get_account(card_no)
                if current is None:
                    raise AccountNotFoundError(f"卡号不存在: {card_no}")
                raise InsufficientBalanceError(
                    f"余额不足：需要 {amount_cents} 分，实际 {current.balance_cents} 分"
                )

            new_balance = self.balance(card_no)
            entry = self._insert_ledger(
                card_no=card_no,
                kind="payment",
                gross_cents=gross_cents,
                amount_cents=-amount_cents,
                merchant=merchant,
                payment_id=payment_id,
                txn_id=txn_id,
                idempotency_key=idempotency_key,
                balance_after=new_balance,
            )
        return entry

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def find_ledger(self, idempotency_key: str) -> LedgerEntry | None:
        row = self._conn.execute(
            "SELECT * FROM ledger WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return self._row_to_entry(row) if row else None

    def list_ledger(self, card_no: str) -> list[LedgerEntry]:
        rows = self._conn.execute(
            "SELECT * FROM ledger WHERE card_no = ? ORDER BY id", (card_no,)
        ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def count_ledger(self, card_no: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM ledger WHERE card_no = ?", (card_no,)
        ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _require_active(self, card_no: str) -> Account:
        account = self.get_account(card_no)
        if account is None:
            raise AccountNotFoundError(f"卡号不存在: {card_no}")
        if account.status != "active":
            raise AccountFrozenError(f"卡号已冻结: {card_no}")
        return account

    def _insert_ledger(
        self,
        *,
        card_no: str,
        kind: str,
        gross_cents: int,
        amount_cents: int,
        merchant: str,
        payment_id: str,
        txn_id: str,
        idempotency_key: str,
        balance_after: int,
    ) -> LedgerEntry:
        created_at = _now()
        try:
            cursor = self._conn.execute(
                "INSERT INTO ledger (card_no, kind, gross_cents, amount_cents, merchant,"
                " payment_id, txn_id, idempotency_key, balance_after_cents, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    card_no,
                    kind,
                    gross_cents,
                    amount_cents,
                    merchant,
                    payment_id,
                    txn_id,
                    idempotency_key,
                    balance_after,
                    created_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # 唯一索引挡下的重复写入，说明并发的两个请求用了同一个幂等键。
            raise IdempotencyConflictError(
                f"幂等键已被占用: {idempotency_key}"
            ) from exc

        return LedgerEntry(
            card_no=card_no,
            kind=kind,
            gross_cents=gross_cents,
            amount_cents=amount_cents,
            merchant=merchant,
            payment_id=payment_id,
            txn_id=txn_id,
            idempotency_key=idempotency_key,
            balance_after_cents=balance_after,
            created_at=created_at,
            id=cursor.lastrowid,
        )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> LedgerEntry:
        return LedgerEntry(
            id=row["id"],
            card_no=row["card_no"],
            kind=row["kind"],
            gross_cents=row["gross_cents"],
            amount_cents=row["amount_cents"],
            merchant=row["merchant"],
            payment_id=row["payment_id"],
            txn_id=row["txn_id"],
            idempotency_key=row["idempotency_key"],
            balance_after_cents=row["balance_after_cents"],
            created_at=row["created_at"],
        )

    def _transaction(self):
        return _Transaction(self._conn)


class _Transaction:
    """极简事务上下文：正常结束提交，异常回滚并原样抛出。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> "_Transaction":
        self._conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self._conn.execute("COMMIT")
        else:
            self._conn.execute("ROLLBACK")
        return False
