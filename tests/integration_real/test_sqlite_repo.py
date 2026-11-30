"""阶段 3：真实 SQLite 仓储测试。

这一层验的是「SQL 真的能跑」：
  - 表建得出来、约束生效、条件更新在余额不足时真的不扣
  - 唯一索引真的能挡住重复幂等键
  - 事务真的会回滚（中途异常不留下脏数据）

桩仓库存的是 dict，它永远不会有「唯一索引冲突」这种错误，
所以这类问题只有连真库才能发现。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.account.sqlite_repo import SqliteAccountRepository
from src.contracts import (
    AccountExistsError,
    AccountFrozenError,
    AccountNotFoundError,
    InsufficientBalanceError,
    Role,
    ValidationError,
)


class TestSchemaAndConstraints:
    def test_tables_created(self, real_db: SqliteAccountRepository, tmp_path):
        conn = sqlite3.connect(tmp_path / "campus_card.db")
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        assert {"accounts", "ledger"} <= names

    def test_checksum_constraint_on_negative_balance(self, real_db, tmp_path):
        """CHECK (balance_cents >= 0) 真的存在于库里，不是靠应用层自觉。"""
        conn = sqlite3.connect(tmp_path / "campus_card.db")
        try:
            real_db.create_account("S1", "张三", Role.STUDENT, 0)
            conn.execute("PRAGMA foreign_keys=ON")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE accounts SET balance_cents = -1 WHERE card_no = 'S1'"
                )
        finally:
            conn.close()

    def test_duplicate_card_is_rejected_by_primary_key(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 0)
        with pytest.raises(AccountExistsError):
            real_db.create_account("S1", "李四", Role.STUDENT, 0)


class TestConditionalUpdate:
    def test_insufficient_balance_does_not_change_row(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 500)
        with pytest.raises(InsufficientBalanceError):
            real_db.charge("S1", 1_000, 1_000, "m", "p", "t", "k1")
        assert real_db.balance("S1") == 500

    def test_exact_balance_succeeds_and_leaves_zero(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 900)
        real_db.charge("S1", 1_000, 900, "m", "p", "t", "k2")
        assert real_db.balance("S1") == 0

    def test_one_cent_over_balance_fails(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 899)
        with pytest.raises(InsufficientBalanceError):
            real_db.charge("S1", 1_000, 900, "m", "p", "t", "k3")
        assert real_db.balance("S1") == 899

    def test_missing_card_is_distinguished_from_insufficient(self, real_db):
        """余额不足和卡不存在要报不同的错，否则上层没法决定是否提示去开卡。"""
        with pytest.raises(AccountNotFoundError):
            real_db.charge("NOPE", 100, 100, "m", "p", "t", "k4")


class TestIdempotencyOnRealDatabase:
    def test_unique_index_rejects_duplicate_key(self, real_db, tmp_path):
        """这一条是桩测不出真库才行的典型：
        桩靠 dict 查重，真库靠 UNIQUE 索引 + 抛 IntegrityError。
        两者的**现象**一样，但**机制**不同，机制错了只有真库会炸。
        """
        real_db.create_account("S1", "张三", Role.STUDENT, 10_000)
        real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-1")

        conn = sqlite3.connect(tmp_path / "campus_card.db")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO ledger (card_no, kind, gross_cents, amount_cents,"
                    " merchant, payment_id, txn_id, idempotency_key,"
                    " balance_after_cents, created_at)"
                    " VALUES ('S1','payment',1000,-900,'m','p','t','key-1',9100,'now')"
                )
        finally:
            conn.close()

    def test_replaying_same_key_returns_original_entry(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 10_000)
        first = real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-2")
        replay = real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-2")

        assert replay.id == first.id
        # 只扣了一次。
        assert real_db.balance("S1") == 9_100
        assert real_db.count_ledger("S1") == 1


class TestTransactionRollback:
    def test_failed_ledger_insert_rolls_back_the_balance_change(
        self, real_db, monkeypatch
    ):
        """余额已更新、写流水时炸了 —— 整个事务必须回滚。

        模拟方式：让 _insert_ledger 抛异常。如果事务没写对，
        余额会停在「扣了钱但没记账」的状态，这是账务系统最怕的事。
        """
        real_db.create_account("S1", "张三", Role.STUDENT, 10_000)

        def boom(**kwargs):
            raise sqlite3.OperationalError("simulated disk failure")

        monkeypatch.setattr(real_db, "_insert_ledger", boom)

        with pytest.raises(sqlite3.OperationalError):
            real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-rollback")

        # 关键断言：余额没变，流水也没有。
        assert real_db.balance("S1") == 10_000
        assert real_db.count_ledger("S1") == 0

    def test_rollback_recovers_and_next_write_works(self, real_db, monkeypatch):
        """回滚之后连接还能继续用 —— 事务状态没被搞坏。"""
        real_db.create_account("S1", "张三", Role.STUDENT, 10_000)
        original = real_db._insert_ledger

        def boom(**kwargs):
            raise sqlite3.OperationalError("simulated")

        monkeypatch.setattr(real_db, "_insert_ledger", boom)
        with pytest.raises(sqlite3.OperationalError):
            real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-a")

        monkeypatch.setattr(real_db, "_insert_ledger", original)
        real_db.charge("S1", 1_000, 900, "m", "p", "t", "key-b")

        assert real_db.balance("S1") == 9_100


class TestPersistence:
    def test_data_survives_reconnect(self, tmp_path):
        """桩的数据在内存里，进程一退就没了；真库的数据要能重连后还在。

        这决定了「服务重启后账还在不在」这种只有真库才需要考虑的问题。
        """
        db_path = tmp_path / "persist.db"
        first = SqliteAccountRepository(db_path)
        first.create_account("S1", "张三", Role.STUDENT, 5_000)
        first.charge("S1", 1_000, 900, "食堂", "p1", "t1", "k1")
        first.close()

        second = SqliteAccountRepository(db_path)
        try:
            assert second.balance("S1") == 4_100
            entries = second.list_ledger("S1")
            assert len(entries) == 1
            assert entries[0].merchant == "食堂"
        finally:
            second.close()

    def test_frozen_account_blocks_writes(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 1_000)
        conn = sqlite3.connect(real_db.db_path)
        try:
            conn.execute("UPDATE accounts SET status='frozen' WHERE card_no='S1'")
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(AccountFrozenError):
            real_db.charge("S1", 100, 100, "m", "p", "t", "k-frozen")


class TestInputValidation:
    def test_empty_card_no(self, real_db):
        with pytest.raises(ValidationError):
            real_db.create_account("", "张三", Role.STUDENT, 0)

    def test_negative_initial_balance(self, real_db):
        with pytest.raises(ValidationError):
            real_db.create_account("S1", "张三", Role.STUDENT, -1)

    def test_non_positive_charge(self, real_db):
        real_db.create_account("S1", "张三", Role.STUDENT, 1_000)
        with pytest.raises(ValidationError):
            real_db.charge("S1", 100, 0, "m", "p", "t", "k0")
