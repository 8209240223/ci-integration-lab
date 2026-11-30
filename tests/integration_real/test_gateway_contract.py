"""阶段 3：真实网关契约测试。

和阶段 2 的区别只有一句话：**这里真的发 HTTP**。
服务是 subprocess 起来的独立进程，请求真的过 socket、真的过 JSON。

因此它能抓到桩永远抓不到的三类问题：
  1. 字段名对不上（真实网关给 txn_id，客户端读 transaction_id）
  2. 地址/端口配错（连不上，桩永远「连得上」）
  3. 对方 API 悄悄改版（金额变字符串、字段改名，状态码还是 200）
"""

from __future__ import annotations

import pytest
import requests

from fake_services.launcher import RunningGateway
from src.contracts import GatewayDeclinedError, GatewayError, GatewayUnavailableError
from src.gateway.http_gateway import HttpPaymentGateway


@pytest.fixture
def client(gateway_process: RunningGateway):
    gateway = HttpPaymentGateway(gateway_process.base_url, timeout=5.0)
    yield gateway
    gateway.close()


def _charge_kwargs(**overrides):
    """每个用例默认拿一个全新的幂等键。

    这一点很关键：网关是按 Idempotency-Key 做重放的，
    如果全文件共用一个键，第二个用例会拿到第一个用例的结果（200 重放），
    402/500 这类分支根本走不到——测试会以「看起来很奇怪的方式」失败。
    """
    import uuid

    base = dict(
        card_no="S2024001",
        amount_cents=8_500,
        merchant="第一食堂",
        idempotency_key=f"idem-{uuid.uuid4().hex}",
    )
    base.update(overrides)
    return base


# ==========================================================================
# 1. 服务真的活着
# ==========================================================================
class TestServiceIsReallyRunning:
    def test_healthz_over_real_socket(self, gateway_process: RunningGateway):
        response = requests.get(f"{gateway_process.base_url}/healthz", timeout=5)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_service_is_a_separate_process(self, gateway_process: RunningGateway):
        """服务在子进程里，不是在本测试进程里 import 出来的 Flask 对象。

        这一条看着像废话，但它是整个阶段 3 的前提：
        如果服务跑在同一个进程里，端口没监听、进程起不来这类问题都不会发生，
        阶段 3 也就退化成阶段 2 了。
        """
        assert gateway_process.process.poll() is None
        assert gateway_process.process.pid > 0


# ==========================================================================
# 2. 网关自己的响应形状（绕过客户端，直接看原始 JSON）
# ==========================================================================
class TestGatewayWireFormat:
    def test_charge_returns_201_with_expected_fields(self, gateway_process: RunningGateway):
        response = requests.post(
            f"{gateway_process.base_url}/api/v1/charges",
            json={
                "card_no": "S2024001",
                "amount_cents": 8_500,
                "merchant": "第一食堂",
            },
            headers={"Idempotency-Key": "wire-1"},
            timeout=5,
        )
        assert response.status_code == 201
        body = response.json()
        # 直接断言线上格式：这几个键是契约的一部分。
        assert set(body) >= {
            "payment_id", "txn_id", "amount_cents", "status", "created_at",
        }
        assert body["amount_cents"] == 8_500
        assert body["txn_id"].startswith("TXN-")

    def test_duplicate_idempotency_key_returns_same_payment(self, gateway_process: RunningGateway):
        url = f"{gateway_process.base_url}/api/v1/charges"
        payload = {"card_no": "S1", "amount_cents": 100, "merchant": "m"}
        headers = {"Idempotency-Key": "wire-dup"}

        first = requests.post(url, json=payload, headers=headers, timeout=5)
        second = requests.post(url, json=payload, headers=headers, timeout=5)

        assert first.status_code == 201
        assert second.status_code == 200          # 重放返回 200，不是再建一单
        assert first.json()["payment_id"] == second.json()["payment_id"]


# ==========================================================================
# 3. 客户端解析：★ 那个坑就在这里 ★
# ==========================================================================
class TestClientParsesRealResponse:
    def test_client_gets_payment_id_and_amount(self, client: HttpPaymentGateway):
        result = client.charge(**_charge_kwargs())
        assert result.payment_id.startswith("pay_")
        assert result.amount_cents == 8_500
        assert result.status == "captured"

    def test_txn_id_field_is_not_lossy(self, client: HttpPaymentGateway):
        """★★★ 这就是那个「只有阶段 3 能抓到」的坑 ★★★

        真实网关的响应体里，清算流水号的字段名是 txn_id。
        但 http_gateway.py 按一份过时的接口文档去读 transaction_id，
        取不到就退回空字符串。

        于是：扣款成功、金额正确、余额正确、payment_id 也有——
        只有 txn_id 悄悄丢了。单元测试和桩测试都断言不了这一点，
        因为它们根本不经过 JSON 这一层。

        默认配置下这条用例**应该失败**，这就是实验要演示的东西。
        修复：设 FIX_CONTRACT=1（或改代码里的字段名）后重跑。
        """
        result = client.charge(**_charge_kwargs(idempotency_key="idem-pit"))
        assert result.txn_id, (
            "客户端没取到网关的清算流水号。\n"
            "真实网关返回的字段名是 txn_id，而客户端读的是 transaction_id。\n"
            "这属于「接口契约漂移」，只有真实依赖集成测试能发现。\n"
            "修复：设置环境变量 FIX_CONTRACT=1 后重跑。"
        )

    def test_public_contract_payment_id_always_present(self, client: HttpPaymentGateway):
        """对照组：这条契约无论坑修没修都必须成立。

        它证明了「坑只影响一个字段」——payment_id 一直是好的，
        所以只看业务结果（扣款成功、余额减少）的测试会全绿，
        这正是这类缺陷能在真实项目里活很久的原因。
        """
        result = client.charge(**_charge_kwargs())
        assert result.payment_id.startswith("pay_")
        assert result.amount_cents == 8_500

    def test_declined_over_limit(self, client: HttpPaymentGateway):
        # 网关限额 100000 分，这里发 200000 分，应返回 402。
        with pytest.raises(GatewayDeclinedError):
            client.charge(**_charge_kwargs(amount_cents=200_000))

    def test_gateway_internal_error_is_unavailable(self, client: HttpPaymentGateway):
        # merchant=BOOM 让网关返回 500，客户端应归类为「不可用」而不是「拒付」。
        with pytest.raises(GatewayUnavailableError):
            client.charge(**_charge_kwargs(merchant="BOOM"))

    def test_missing_idempotency_key_is_400(self, client: HttpPaymentGateway):
        # 客户端总是会带 key，这里直接打原始接口验证网关的校验。
        response = requests.post(
            f"{client.base_url}/api/v1/charges",
            json={"card_no": "S1", "amount_cents": 100, "merchant": "m"},
            timeout=5,
        )
        assert response.status_code == 400


# ==========================================================================
# 4. 桩永远抓不到的两类故障
# ==========================================================================
class TestFailuresOnlyRealDependenciesShow:
    def test_wrong_address_raises_unavailable(self, gateway_process: RunningGateway):
        """地址配错。桩和 Mock 永远「连得上」，因为它们没有地址。

        注意这里断言的是**异常类型**而不是错误文案：
        127.0.0.1:1 在本机既可能是 ConnectionRefused，也可能被
        系统当成「连不通」而超时，两种都由 requests 抛 RequestException，
        客户端统一包装成 GatewayUnavailableError。断言文案会不稳。
        """
        bad = HttpPaymentGateway("http://127.0.0.1:1", timeout=1.0)
        try:
            with pytest.raises(GatewayUnavailableError):
                bad.charge(**_charge_kwargs())
        finally:
            bad.close()

    def test_api_schema_drift_is_detected(self, gateway_process: RunningGateway):
        """对方 API 改版：字段全改名、金额变字符串、状态码仍是 200。

        桩实现不可能出现这种漂移（它的返回类型是编译期就定死的 dataclass），
        所以这类问题只有打真实服务才能发现。
        """
        drifted = HttpPaymentGateway(
            f"{gateway_process.base_url}/api/v1/_drift", timeout=5.0
        )
        try:
            with pytest.raises(GatewayError):
                drifted.charge(**_charge_kwargs())
        finally:
            drifted.close()

    def test_timeout_is_classified_as_unavailable(self, gateway_process: RunningGateway):
        """超时 → 归类为「不可用」而不是「拒付」。

        merchant="SLOW" 让服务端 sleep 1.5s，客户端只等 0.3s。
        这里走的是完整的客户端链路，所以能验证 `requests.Timeout`
        真的被包装成了 GatewayUnavailableError——
        而不是让一个裸 requests 异常穿透到业务层。
        """
        impatient = HttpPaymentGateway(gateway_process.base_url, timeout=0.3)
        try:
            with pytest.raises(GatewayUnavailableError):
                impatient.charge(**_charge_kwargs(merchant="SLOW"))
        finally:
            impatient.close()
