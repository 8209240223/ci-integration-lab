"""端到端：一条完整业务链路，从下单到落库逐点断言。

链路：
    学生账户 → 下单 128 元 → 算折后价 → 余额检查 → 真实 HTTP 扣款
    → 本地扣余额 → 写流水 → 直接查 SQLite 原始行确认真的落库

为什么 e2e 还要单独一层：阶段 3 是「一个模块对一个真依赖」，
e2e 是「所有真依赖装在一起」。阶段 3 全绿但 e2e 挂，
通常说明模块之间对「谁负责什么」的理解不一致。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.card.service import CampusCardService
from src.contracts import (
    AccountFrozenError,
    GatewayDeclinedError,
    InsufficientBalanceError,
    Role,
)


def _open_student_card(service: CampusCardService, balance_cents: int = 20_000):
    return service.open_account("S2024001", "张三", Role.STUDENT, balance_cents)


class TestHappyPath:
    def test_student_order_pays_discounted_price_and_lands_in_db(
        self, real_service: CampusCardService, real_db, tmp_path
    ):
        """★ 主链路 ★

        原价 128 元（12800 分），学生 9 折 → 11520 分，满 100 元再减 500 → 11020 分。
        """
        _open_student_card(real_service, 20_000)

        receipt = real_service.pay(
            "S2024001", 12_800, "第一食堂", "e2e-order-1"
        )

        # 1) 算价正确
        assert receipt.gross_cents == 12_800
        assert receipt.payable_cents == 11_020
        assert receipt.saved_cents == 1_780

        # 2) 网关真的返回了单号
        #    这里只断言 payment_id，不断言 txn_id：
        #    字段名对不对是「客户端与网关的契约」，归阶段 3 管；
        #    e2e 关心的是业务链路本身走通。分层边界要守住，
        #    否则一个字段名问题会让三层一起红，定位反而更难。
        assert receipt.payment_id.startswith("pay_")

        # 3) 余额真的少了（再查一次，不信返回值）
        assert real_service.balance("S2024001") == 20_000 - 11_020

        # 4) 直接查 SQLite 原始行 —— 绕开仓储，证明「真的落库」而不是「仓储对象内存里存着」
        db_path = tmp_path / "campus_card.db"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM ledger WHERE card_no = 'S2024001'"
            ).fetchall()
            account_row = conn.execute(
                "SELECT balance_cents FROM accounts WHERE card_no = 'S2024001'"
            ).fetchone()
        finally:
            conn.close()

        assert len(rows) == 1
        row = rows[0]
        assert row["kind"] == "payment"
        assert row["gross_cents"] == 12_800
        assert row["amount_cents"] == -11_020
        assert row["merchant"] == "第一食堂"
        assert row["payment_id"] == receipt.payment_id
        assert row["balance_after_cents"] == 8_980
        assert account_row["balance_cents"] == 8_980

    def test_recharge_then_pay_full_chain(self, real_service, tmp_path):
        """先充值再消费，验证两条写路径在同一张表上不打架。"""
        _open_student_card(real_service, 0)

        real_service.recharge("S2024001", 10_000)
        assert real_service.balance("S2024001") == 10_000

        receipt = real_service.pay("S2024001", 5_000, "超市", "e2e-order-2")
        # 5000 分原价，学生 9 折 = 4500，未到满减门槛。
        assert receipt.payable_cents == 4_500
        assert real_service.balance("S2024001") == 5_500

        entries = real_service.statement("S2024001")
        assert [e.kind for e in entries] == ["recharge", "payment"]
        # 余额快照能串成链：后一条 = 前一条 + 本条 amount_cents。
        assert entries[1].balance_after_cents == (
            entries[0].balance_after_cents + entries[1].amount_cents
        )

    def test_teacher_and_regular_get_different_prices(self, real_service):
        """同一笔消费，三种身份三个价，且都真的走了网关。"""
        real_service.open_account("T001", "李老师", Role.TEACHER, 50_000)
        real_service.open_account("R001", "王先生", Role.REGULAR, 50_000)

        teacher = real_service.pay("T001", 5_000, "食堂", "e2e-t")
        regular = real_service.pay("R001", 5_000, "食堂", "e2e-r")

        assert teacher.payable_cents == 4_000   # 8 折
        assert regular.payable_cents == 5_000   # 原价
        assert real_service.balance("T001") == 46_000
        assert real_service.balance("R001") == 45_000


class TestFailurePathsEndToEnd:
    def test_insufficient_balance_never_reaches_gateway (
        self, real_service, gateway_process
    ):
        """余额不足时，网关的计数不该增加 —— 用网关自己的统计接口验证。"""
        import requests

        def charge_count() -> int:
            return requests.get(
                f"{gateway_process.base_url}/api/v1/_stats", timeout=5
            ).json()["charges"]

        _open_student_card(real_service, 100)
        before = charge_count()

        with pytest.raises(InsufficientBalanceError):
            real_service.pay("S2024001", 10_000, "食堂", "e2e-insufficient")

        assert charge_count() == before
        assert real_service.balance("S2024001") == 100

    def test_declined_by_gateway_leaves_no_trace(self, real_service, tmp_path):
        """网关拒付后，本地既不能扣钱也不能留流水。"""
        _open_student_card(real_service, 500_000)

        with pytest.raises(GatewayDeclinedError):
            # 超过网关单笔限额（100000 分）
            real_service.pay("S2024001", 200_000, "食堂", "e2e-declined")

        assert real_service.balance("S2024001") == 500_000
        assert real_service.statement("S2024001") == []

    def test_frozen_card_blocks_whole_flow(self, real_service, tmp_path):
        _open_student_card(real_service, 20_000)
        conn = sqlite3.connect(tmp_path / "campus_card.db")
        try:
            conn.execute(
                "UPDATE accounts SET status='frozen' WHERE card_no='S2024001'"
            )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(AccountFrozenError):
            real_service.pay("S2024001", 1_000, "食堂", "e2e-frozen")

        assert real_service.balance("S2024001") == 20_000


class TestEndToEndGuarantees:
    def test_ledger_and_balance_are_always_consistent(self, real_service, tmp_path):
        """跑一串混合操作，最后校验「流水累加 == 余额」。

        这是账务系统的核心不变式，也是 e2e 最该断言的一条：
        单模块测试都过，不代表拼起来仍满足这个不变式。
        """
        _open_student_card(real_service, 0)
        real_service.recharge("S2024001", 30_000)
        real_service.pay("S2024001", 1_200, "食堂", "e2e-consistency-1")
        real_service.pay("S2024001", 12_800, "超市", "e2e-consistency-2")
        real_service.recharge("S2024001", 5_000)

        entries = real_service.statement("S2024001")
        total = sum(e.amount_cents for e in entries)
        # 30000 充值；1200 原价学生 9 折 = 1080；12800 折后 11520 再减 500 = 11020；
        # 5000 充值。合计 30000 - 1080 - 11020 + 5000 = 22900。
        assert total == 22_900
        assert real_service.balance("S2024001") == total

    def test_every_ledger_row_carries_gateway_ids(self, real_service, tmp_path):
        """支付流水必须带上网关的支付单号（payment_id），否则对账时无从追溯。

        txn_id 是「客户端有没有正确解析网关字段」的问题，
        由 tests/integration_real 的 test_txn_id_field_is_not_lossy 负责。
        这里只验业务层确实把网关返回的单号原样写进了流水。
        """
        _open_student_card(real_service, 20_000)
        real_service.pay("S2024001", 5_000, "食堂", "e2e-ids")

        payment_rows = [e for e in real_service.statement("S2024001") if e.kind == "payment"]
        assert len(payment_rows) == 1
        row = payment_rows[0]
        assert row.payment_id.startswith("pay_")
        assert row.idempotency_key == "e2e-ids"
