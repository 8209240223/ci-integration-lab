"""手写桩：支付网关的内存版。

和 Mock 的区别（这是阶段 2 存在的全部理由）：
  1. Mock 是测试代码里临时造的，只活在单个用例里；
     桩是一个有明确契约的正式实现，可以被多个用例、多个模块共用。
  2. Mock 只记录「被调了什么」，桩真的会**改变自身状态**——
     调用 charge 之后 gateway.charged 里就真的多了一条记录，
     用同一张卡付两次，桩能记两次，余额也是真的减两次。
  3. 桩的签名和真实实现完全一致，所以「接口能不能对接」这一层它验得动，
     Mock 验不动（Mock 对任何签名都照单全收，写错了也不报错）。

它验不了的：真实 HTTP 的字段名、状态码、超时、序列化。
那些必须等阶段 3。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from src.contracts import ChargeResult, GatewayDeclinedError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StubGateway:
    """实现 contracts.PaymentGateway 协议。

    可配置：
      decline: 下一次 charge 直接抛 GatewayDeclinedError
      fail_next: 下一次 charge 抛 RuntimeError，用来测「网关炸了本地是否不记账」
      fail_reason: 自定义失败原因

    状态：
      charged: 所有成功扣款的记录，按调用顺序累积（有状态，累加的）
    """

    def __init__(
        self,
        *,
        decline: bool = False,
        fail_next: bool = False,
        fail_reason: str = "",
    ) -> None:
        self.decline = decline
        self.fail_next = fail_next
        self.fail_reason = fail_reason
        self.charged: list[ChargeResult] = []
        self.calls: list[dict] = []

    # ------------------------------------------------------------------
    def charge(
        self,
        *,
        card_no: str,
        amount_cents: int,
        merchant: str,
        idempotency_key: str,
    ) -> ChargeResult:
        self.calls.append(
            {
                "card_no": card_no,
                "amount_cents": amount_cents,
                "merchant": merchant,
                "idempotency_key": idempotency_key,
            }
        )

        if self.fail_next:
            self.fail_next = False  # 只失败一次，第二个用例不受影响
            raise RuntimeError(self.fail_reason or "stub gateway: simulated outage")

        if self.decline:
            raise GatewayDeclinedError("stub gateway: declined by risk control")

        result = ChargeResult(
            payment_id=f"stub_pay_{uuid.uuid4().hex[:12]}",
            txn_id=f"STUB-TXN-{uuid.uuid4().hex[:12].upper()}",
            amount_cents=amount_cents,
            status="captured",
            created_at=_now(),
        )
        self.charged.append(result)
        return result

    # ------------------------------------------------------------------
    def total_charged_cents(self) -> int:
        """累计扣了多少分。桩能算这个数，Mock 算不了。"""
        return sum(c.amount_cents for c in self.charged)
