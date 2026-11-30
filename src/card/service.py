"""校园卡结算的核心编排。

这一层只负责「顺序」和「异常处理」，具体怎么算折扣交给 pricing，
钱怎么存交给 repo，怎么扣款交给 gateway。三个依赖都是构造时注入的接口，
所以同一份代码可以被三种替身驱动：Mock、手写桩、真实实现。
"""

from __future__ import annotations

import uuid

from src.contracts import (
    AccountFrozenError,
    AccountNotFoundError,
    AccountRepository,
    ChargeResult,
    InsufficientBalanceError,
    PaymentGateway,
    PaymentReceipt,
    PaymentReconciliationRequired,
    Role,
)
from src.pricing.discounts import quote


def new_idempotency_key(prefix: str = "idem") -> str:
    """生成幂等键。真实系统由调用方（前端/网关）生成并重试时复用同一个键。"""
    return f"{prefix}_{uuid.uuid4().hex}"


class CampusCardService:
    """校园卡结算服务。

    依赖倒置在这里体现得最直接：构造参数的类型标注是 Protocol，
    传 Mock、传桩、传真对象都行，服务本身不知道也不关心。
    """

    def __init__(
        self,
        repo: AccountRepository,
        gateway: PaymentGateway,
    ) -> None:
        self._repo = repo
        self._gateway = gateway

    # ------------------------------------------------------------------
    def open_account(
        self,
        card_no: str,
        owner: str,
        role: Role,
        initial_cents: int = 0,
    ):
        return self._repo.create_account(card_no, owner, role, initial_cents)

    def balance(self, card_no: str) -> int:
        return self._repo.balance(card_no)

    def recharge(self, card_no: str, amount_cents: int) -> PaymentReceipt:
        """充值。充值不走支付网关，直接进账户。"""
        key = new_idempotency_key("recharge")
        entry = self._repo.recharge(card_no, amount_cents, key)
        return PaymentReceipt(
            card_no=card_no,
            gross_cents=entry.gross_cents,
            payable_cents=entry.amount_cents,
            saved_cents=0,
            balance_after_cents=entry.balance_after_cents,
            payment_id="",
            txn_id="",
            ledger_id=entry.id,
        )

    # ------------------------------------------------------------------
    def pay(
        self,
        card_no: str,
        gross_cents: int,
        merchant: str,
        idempotency_key: str,
    ) -> PaymentReceipt:
        """一次完整支付：查身份 → 算价 → 查余额 → 网关扣款 → 本地扣余额并记账。

        顺序上有一个刻意的选择：**先确保余额够，再调网关**。
        这样最坏情况只是「网关扣了、本地记账失败」，而不是「余额不够还去扣网关」。
        但即便如此，「网关成功 + 本地失败」仍需要人工对账——
        这是本实验简化流程的已知代价，README 里如实写明。
        """
        if not idempotency_key:
            raise ValueError("idempotency_key 不能为空")

        account = self._repo.get_account(card_no)
        if account is None:
            raise AccountNotFoundError(f"卡号不存在: {card_no}")

        # 冻结卡必须在调网关之前挡住。
        # 如果放到最后让仓储去拦，钱已经在网关扣掉了，只能靠人工对账救——
        # 这是 e2e 层才暴露出来的顺序问题（阶段 2 的桩测试没覆盖冻结卡）。
        if account.status != "active":
            raise AccountFrozenError(f"卡号已冻结: {card_no}")

        priced = quote(gross_cents, account.role)

        if account.balance_cents < priced.payable_cents:
            raise InsufficientBalanceError(
                f"余额不足：应付 {priced.payable_cents} 分，"
                f"实际 {account.balance_cents} 分"
            )

        charge = self._gateway.charge(
            card_no=card_no,
            amount_cents=priced.payable_cents,
            merchant=merchant,
            idempotency_key=idempotency_key,
        )

        try:
            entry = self._repo.charge(
                card_no=card_no,
                gross_cents=priced.gross_cents,
                amount_cents=priced.payable_cents,
                merchant=merchant,
                payment_id=charge.payment_id,
                txn_id=charge.txn_id,
                idempotency_key=idempotency_key,
            )
        except Exception as exc:
            # 钱已经扣了，账没记上：必须让上层知道要人工对账，不能静默吞掉。
            # 这里刻意捕获所有 Exception 而不只是 CampusCardError——
            # 仓储真实失败时抛的是 sqlite3.OperationalError 这类底层异常，
            # 它同样意味着「钱扣了、账没记上」，语义上没有区别。
            raise PaymentReconciliationRequired(
                f"网关已扣款 {charge.payment_id}（{priced.payable_cents} 分），"
                f"但本地记账失败：{exc}"
            ) from exc

        return PaymentReceipt(
            card_no=card_no,
            gross_cents=priced.gross_cents,
            payable_cents=priced.payable_cents,
            saved_cents=priced.saved_cents,
            balance_after_cents=entry.balance_after_cents,
            payment_id=charge.payment_id,
            txn_id=charge.txn_id,
            ledger_id=entry.id,
        )

    # ------------------------------------------------------------------
    def statement(self, card_no: str) -> list:
        """查流水。"""
        return self._repo.list_ledger(card_no)
