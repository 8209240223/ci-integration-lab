"""阶段 1：单元测试。

特征（对应课件「单元测试」一章）：
  - 被测单元独立，所有外部依赖用 Mock 切断
  - 毫秒级、不碰磁盘、不碰网络
  - 只验「输入 → 输出」和「调用关系」，不验依赖是否真的能连上

这一层能验什么：折扣算法、金额边界、余额校验、调用参数。
这一层验不了什么：网关返回的字段名对不对、SQL 会不会失败、
桩和真实实现的签名是否一致——因为 Mock 对任何调用都照单全收。
"""

from __future__ import annotations

import pytest
from unittest.mock import Mock, call

from src.card.service import CampusCardService
from src.contracts import (
    Account,
    AccountNotFoundError,
    AccountRepository,
    ChargeResult,
    InsufficientBalanceError,
    PaymentGateway,
    Role,
    ValidationError,
)
from src.pricing.discounts import (
    MAX_CHARGE_CENTS,
    MIN_CHARGE_CENTS,
    REBATE_CENTS,
    REBATE_THRESHOLD_CENTS,
    quote,
    role_rate_bp,
)


# ==========================================================================
# 1. 折扣算法：纯函数，最典型的单元测试对象
# ==========================================================================
class TestPricing:
    def test_student_gets_ten_percent_off(self):
        # 100 元原价、学生 9 折，还没到满减门槛（100 元）。应付 90 元。
        result = quote(10_000, Role.STUDENT)
        assert result.rate_bp == 9000
        assert result.discounted_cents == 9_000
        assert result.rebate_cents == 500  # 原价刚好 100 元，触发满减
        assert result.payable_cents == 8_500
        assert result.saved_cents == 1_500

    def test_teacher_gets_twenty_percent_off(self):
        # 99 元、教师 8 折：7920 分，未到满减门槛。
        result = quote(9_900, Role.TEACHER)
        assert result.discounted_cents == 7_920
        assert result.rebate_cents == 0
        assert result.payable_cents == 7_920

    def test_regular_pays_full_price(self):
        result = quote(5_000, Role.REGULAR)
        assert result.rate_bp == 10_000
        assert result.payable_cents == 5_000
        assert result.saved_cents == 0

    def test_rebate_threshold_uses_gross_price_not_discounted(self):
        # 这是最容易写错的一条：门槛看的是原价。
        # 原价 99.99 元：不打折也只是 9999 分，不够门槛。
        assert quote(9_999, Role.REGULAR).rebate_cents == 0
        # 原价 100.00 元：到了门槛，即使学生折后只有 9000 分，也该减 500。
        at_threshold = quote(REBATE_THRESHOLD_CENTS, Role.STUDENT)
        assert at_threshold.rebate_cents == REBATE_CENTS
        assert at_threshold.payable_cents == 8_500

    def test_discount_then_rebate_order_matters(self):
        # 先折后减：10000 * 0.9 - 500 = 8500
        # 若先减后折：(10000 - 500) * 0.9 = 8550
        # 两个结果不同，这条用例把当前实现的选择钉死。
        assert quote(10_000, Role.STUDENT).payable_cents == 8_500

    @pytest.mark.parametrize(
        "gross, role, expected",
        [
            (1, Role.STUDENT, 1),      # 1 分 * 0.9 = 0，被最低 1 分兜底
            (1, Role.TEACHER, 1),
            (1, Role.REGULAR, 1),
            (2, Role.STUDENT, 1),      # 2 * 0.9 = 1.8 → 向下取整 1
            (3, Role.STUDENT, 2),      # 3 * 0.9 = 2.7 → 2
            (11, Role.STUDENT, 9),     # 11 * 0.9 = 9.9 → 9
        ],
    )
    def test_floor_rounding_and_minimum(self, gross, role, expected):
        assert quote(gross, role).payable_cents == expected

    def test_minimum_charge_never_below_one_cent(self):
        assert quote(1, Role.TEACHER).payable_cents >= MIN_CHARGE_CENTS

    @pytest.mark.parametrize("bad", [0, -1, -100])
    def test_rejects_non_positive_amount(self, bad):
        with pytest.raises(ValidationError):
            quote(bad, Role.STUDENT)

    def test_rejects_amount_over_limit(self):
        with pytest.raises(ValidationError):
            quote(MAX_CHARGE_CENTS + 1, Role.STUDENT)

    def test_accepts_exact_limit(self):
        # 边界值：正好等于上限应当通过
        assert quote(MAX_CHARGE_CENTS, Role.REGULAR).gross_cents == MAX_CHARGE_CENTS

    @pytest.mark.parametrize("bad", ["100", 100.0, True, None])
    def test_rejects_non_integer_amount(self, bad):
        with pytest.raises(ValidationError):
            quote(bad, Role.STUDENT)

    def test_rejects_unknown_role(self):
        with pytest.raises(ValidationError):
            role_rate_bp("vip")

    def test_accepts_role_as_plain_string(self):
        # 接口协议里 role 是 Role，但 HTTP/数据库传来的是字符串，允许被归一化。
        assert role_rate_bp("student") == 9000


# ==========================================================================
# 2. 支付编排：用 Mock 断言「调用关系」
# ==========================================================================
def _account(balance: int, role: Role = Role.STUDENT) -> Account:
    return Account(
        card_no="S2024001", owner="张三", role=role,
        balance_cents=balance, status="active",
    )


class TestPaymentOrchestration:
    def test_pay_calls_gateway_with_discounted_amount(self, mock_repo):
        mock_repo.get_account.return_value = _account(20_000)
        mock_repo.charge.return_value = Mock(
            id=1, balance_after_cents=11_500, amount_cents=-8_500,
            gross_cents=10_000,
        )
        gateway = Mock(spec=PaymentGateway)
        gateway.charge.return_value = ChargeResult(
            payment_id="pay_1", txn_id="TXN-1", amount_cents=8_500,
        )

        service = CampusCardService(repo=mock_repo, gateway=gateway)
        receipt = service.pay("S2024001", 10_000, "第一食堂", "idem-001")

        # 断言调用参数：这一步是 Mock 的看家本领，桩只能事后看记录。
        gateway.charge.assert_called_once_with(
            card_no="S2024001",
            amount_cents=8_500,      # 是折后价，不是原价
            merchant="第一食堂",
            idempotency_key="idem-001",
        )
        assert receipt.payable_cents == 8_500
        assert receipt.saved_cents == 1_500

    def test_pay_does_not_call_gateway_when_balance_insufficient(self, mock_repo):
        mock_repo.get_account.return_value = _account(1_000)  # 只有 10 元
        gateway = Mock(spec=PaymentGateway)
        service = CampusCardService(repo=mock_repo, gateway=gateway)

        with pytest.raises(InsufficientBalanceError):
            service.pay("S2024001", 10_000, "第一食堂", "idem-002")

        # 钱不够就不该去打扰网关——这是 Mock 才能干脆验到的「没发生的事」。
        gateway.charge.assert_not_called()
        mock_repo.charge.assert_not_called()

    def test_pay_does_not_touch_local_ledger_when_gateway_declines(self, mock_repo):
        from src.contracts import GatewayDeclinedError

        mock_repo.get_account.return_value = _account(20_000)
        gateway = Mock(spec=PaymentGateway)
        gateway.charge.side_effect = GatewayDeclinedError("风控拒绝")
        service = CampusCardService(repo=mock_repo, gateway=gateway)

        with pytest.raises(GatewayDeclinedError):
            service.pay("S2024001", 10_000, "第一食堂", "idem-003")

        # 网关拒付，本地绝不能记账（否则钱没扣、余额却少了）。
        mock_repo.charge.assert_not_called()

    def test_unknown_card_raises_before_calling_anything(self, mock_repo):
        mock_repo.get_account.return_value = None
        gateway = Mock(spec=PaymentGateway)
        service = CampusCardService(repo=mock_repo, gateway=gateway)

        with pytest.raises(AccountNotFoundError):
            service.pay("NOPE", 1_000, "第一食堂", "idem-004")

        gateway.charge.assert_not_called()
        mock_repo.charge.assert_not_called()

    def test_reconciliation_error_when_ledger_write_fails_after_charge(self, mock_repo):
        """网关扣了、本地记账失败，必须抛出需要人工对账的异常，不能静默。"""
        from src.contracts import PaymentReconciliationRequired

        mock_repo.get_account.return_value = _account(20_000)
        mock_repo.charge.side_effect = RuntimeError("disk full")
        gateway = Mock(spec=PaymentGateway)
        gateway.charge.return_value = ChargeResult(
            payment_id="pay_1", txn_id="TXN-1", amount_cents=8_500,
        )
        service = CampusCardService(repo=mock_repo, gateway=gateway)

        with pytest.raises(PaymentReconciliationRequired) as exc_info:
            service.pay("S2024001", 10_000, "第一食堂", "idem-005")

        assert "pay_1" in str(exc_info.value)

    def test_rejects_empty_idempotency_key(self, mock_repo):
        service = CampusCardService(repo=mock_repo, gateway=Mock(spec=PaymentGateway))
        with pytest.raises(ValueError):
            service.pay("S2024001", 1_000, "第一食堂", "")

    def test_recharge_records_positive_entry(self, mock_repo):
        mock_repo.recharge.return_value = Mock(
            id=7, gross_cents=5_000, amount_cents=5_000, balance_after_cents=25_000,
        )
        service = CampusCardService(repo=mock_repo, gateway=Mock(spec=PaymentGateway))

        receipt = service.recharge("S2024001", 5_000)

        assert receipt.balance_after_cents == 25_000
        args = mock_repo.recharge.call_args.args
        assert args[0] == "S2024001"
        assert args[1] == 5_000
        assert args[2].startswith("recharge_")


# ==========================================================================
# 3. 契约签名：Mock 能验到的一点点「结构正确性」
# ==========================================================================
class TestProtocolShape:
    def test_mock_satisfies_protocol_by_spec(self):
        """spec=PaymentGateway 的 Mock 只接受协议里定义的方法。

        注意这条用例说明的是 Mock 的边界：它能发现「方法名拼错」，
        但发现不了「参数名/字段名与真实实现对不上」——
        因为原则上 Mock 接受的任何 kwargs，真实网关都可能在 JSON 那一层拒绝。
        """
        gateway = Mock(spec=PaymentGateway)
        assert hasattr(gateway, "charge")
        assert not hasattr(gateway, "refund")  # 协议里没有，Mock 也不给

    def test_service_accepts_mock_repo_and_gateway(self, mock_repo):
        service = CampusCardService(repo=mock_repo, gateway=Mock(spec=PaymentGateway))
        assert isinstance(service, CampusCardService)

    def test_real_classes_declare_protocol_methods(self):
        """不连任何服务，只检查真实实现/桩「有没有这个签名」。"""
        from src.account.sqlite_repo import SqliteAccountRepository
        from src.gateway.http_gateway import HttpPaymentGateway
        from stub.stub_gateway import StubGateway
        from stub.stub_repo import StubAccountRepo

        for cls in (HttpPaymentGateway, StubGateway):
            assert isinstance(cls, type)
            assert callable(getattr(cls, "charge"))
        for cls in (SqliteAccountRepository, StubAccountRepo):
            for method in (
                "create_account", "get_account", "recharge",
                "charge", "find_ledger", "list_ledger", "balance",
            ):
                assert callable(getattr(cls, method)), f"{cls.__name__}.{method} 缺失"
