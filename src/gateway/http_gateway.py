"""真实支付网关的 HTTP 客户端。

和桩的区别只有一条：它真的把请求发到 127.0.0.1 的某个端口上，
真的经过 JSON 编解码。阶段 3 之前的所有替身都绕过了这一层，
所以字段名、状态码、超时这些「协议层」的问题只能在阶段 3 暴露。
"""

from __future__ import annotations

import os

import requests

from src.contracts import (
    ChargeResult,
    GatewayDeclinedError,
    GatewayError,
    GatewayUnavailableError,
    ValidationError,
)

# ---------------------------------------------------------------------------
# 故意埋的契约坑（实验用，生产代码不该这么写）
#
# 真实网关的响应体里，清算流水号的字段名是 txn_id。
# 这个客户端却按一份过时的接口文档去读 transaction_id，取不到就退回空字符串。
# 结果：扣款成功、业务流程继续、金额和余额都对，只有「流水号落库」这一环
# 悄悄丢了一个字段，任何只看业务结果的断言都发现不了。
#
# 桩实现（stub/stub_gateway.py）返回的是 ChargeResult 对象，压根不经过 JSON，
# 所以阶段 2 永远看不到这个差异；单元测试更看不到，它连客户端都不加载。
#
# 设 FIX_CONTRACT=1 切换到正确字段名即可修复。
# 复现与修复步骤见 README「故意埋的坑」一节。
# ---------------------------------------------------------------------------
_TXN_FIELD = "txn_id" if os.environ.get("FIX_CONTRACT") == "1" else "transaction_id"


class HttpPaymentGateway:
    """实现 contracts.PaymentGateway 协议。

    base_url 例如 http://127.0.0.1:54321，不带结尾斜杠。
    session 允许测试注入，默认自己建一个。
    """

    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        session: requests.Session | None = None,
    ) -> None:
        if not base_url:
            raise ValidationError("base_url 不能为空")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session or requests.Session()

    # ------------------------------------------------------------------
    # 对外接口：与桩、与 Mock 保持同一个签名
    # ------------------------------------------------------------------
    def charge(
        self,
        *,
        card_no: str,
        amount_cents: int,
        merchant: str,
        idempotency_key: str,
    ) -> ChargeResult:
        payload = {
            "card_no": card_no,
            "amount_cents": amount_cents,
            "merchant": merchant,
        }
        headers = {"Idempotency-Key": idempotency_key}

        try:
            response = self._session.post(
                f"{self.base_url}/api/v1/charges",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.Timeout as exc:
            # 超时是最难处理的一种：钱可能已经扣了，也可能没有。
            raise GatewayUnavailableError(f"支付网关超时: {exc}") from exc
        except requests.RequestException as exc:
            # 连不上通常是「地址配错了」或「服务没起来」——
            # 这正是阶段 3 要覆盖、桩永远覆盖不到的一类故障。
            raise GatewayUnavailableError(
                f"支付网关不可达 ({self.base_url}): {exc}"
            ) from exc

        return self._parse(response, amount_cents)

    def close(self) -> None:
        self._session.close()

    # ------------------------------------------------------------------
    # 内部：响应解析
    # ------------------------------------------------------------------
    def _parse(self, response: requests.Response, expected_cents: int) -> ChargeResult:
        if response.status_code == 402:
            raise GatewayDeclinedError(self._error_text(response, "网关拒付"))
        if response.status_code == 409:
            # 网关把重复的幂等键当冲突抛回来，也归到业务错误里，不重试。
            raise GatewayError(self._error_text(response, "幂等键冲突"))
        if response.status_code >= 500:
            raise GatewayUnavailableError(
                self._error_text(response, "网关内部错误")
            )
        if response.status_code not in (200, 201):
            raise GatewayError(
                f"网关返回未预期状态码 {response.status_code}: {response.text[:200]}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            # 返回体不是 JSON：网关换了实现、或者中间被代理插了一页 HTML。
            raise GatewayError(f"网关返回体不是合法 JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise GatewayError(f"网关返回体不是对象: {type(body).__name__}")

        amount = body.get("amount_cents")
        if amount != expected_cents:
            # 金额对不上必须立刻失败，绝不能按自己的金额继续记账。
            raise GatewayError(
                f"网关返回金额 {amount!r} 与请求金额 {expected_cents} 不一致"
            )

        payment_id = str(body.get("payment_id") or "")
        if not payment_id:
            raise GatewayError("网关返回体缺少 payment_id")

        # ↓↓↓ 这里就是那个坑：读的是 transaction_id，真实网关给的是 txn_id。
        txn_id = str(body.get(_TXN_FIELD) or "")

        return ChargeResult(
            payment_id=payment_id,
            txn_id=txn_id,
            amount_cents=int(amount),
            status=str(body.get("status") or "captured"),
            created_at=str(body.get("created_at") or ""),
        )

    @staticmethod
    def _error_text(response: requests.Response, prefix: str) -> str:
        try:
            body = response.json()
        except ValueError:
            return f"{prefix} (HTTP {response.status_code}): {response.text[:200]}"
        return f"{prefix} (HTTP {response.status_code}): {body.get('reason') or body}"
