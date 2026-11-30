"""真实依赖：一个用 Flask 写的支付网关，监听 127.0.0.1。

阶段 3 的 fixture 会用 subprocess 把这个模块真的起起来，
测试通过 HTTP 打过去——不是 TestClient，不走进程内调用。
这样「端口、序列化、状态码、超时」这些真实世界的东西才会被真的走一遍。

接口约定（README 与 tests/integration_real 都以此为准）：

    POST /api/v1/charges
      请求头  Idempotency-Key: <唯一的键>
      请求体  {"card_no": "...", "amount_cents": 1234, "merchant": "..."}
      201     {"payment_id": "pay_xxx", "txn_id": "TXN-XXXX", "amount_cents": 1234,
               "status": "captured", "created_at": "..."}
      200     同一个 Idempotency-Key 重放，返回第一次的结果
      400     参数缺失
      402     金额超过单笔限额，拒付
      500     merchant 为 "BOOM" 时故意报错，用来测错误分支

    GET  /api/v1/charges/<payment_id>   查单
    GET  /api/v1/_stats                 {"charges": n}，测试用，数一共扣了几次
    GET  /healthz                       {"status": "ok"}
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, request

# 单笔限额：超过这个金额一律拒付，测试用它来触发 402。
DEFAULT_DECLINE_OVER_CENTS = 100_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_app(decline_over_cents: int = DEFAULT_DECLINE_OVER_CENTS) -> Flask:
    app = Flask(__name__)
    app.config["DECLINE_OVER_CENTS"] = decline_over_cents

    # 这两个字典就是这个「网关」的全部状态，放在进程内存里。
    # 它是真实依赖：服务一停，状态就没了——这一点和 SQLite 不同，测试里要注意。
    charges: dict[str, dict] = {}
    by_idempotency_key: dict[str, str] = {}

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok"})

    @app.get("/api/v1/_stats")
    def stats():
        return jsonify({"charges": len(charges)})

    @app.post("/api/v1/charges")
    def create_charge():
        idem_key = request.headers.get("Idempotency-Key", "").strip()
        if not idem_key:
            return jsonify({"error": "missing_idempotency_key"}), 400

        body = request.get_json(silent=True) or {}
        card_no = str(body.get("card_no") or "").strip()
        merchant = str(body.get("merchant") or "").strip()
        amount = body.get("amount_cents")

        if not card_no or not merchant or not isinstance(amount, int) or amount <= 0:
            return jsonify({"error": "invalid_request"}), 400

        # 幂等重放：同一个键第二次来，返回第一次的结果，绝不重复扣款。
        if idem_key in by_idempotency_key:
            payment_id = by_idempotency_key[idem_key]
            return jsonify(charges[payment_id]), 200

        if merchant == "BOOM":
            return jsonify({"error": "gateway_internal_error"}), 500

        # 和 merchant="BOOM" 对称的调试钩子：让服务端真的慢下来。
        # 用来测客户端超时——靠「服务端确实慢」比靠极小的客户端超时稳定。
        if merchant == "SLOW":
            time.sleep(1.5)

        if amount > app.config["DECLINE_OVER_CENTS"]:
            return (
                jsonify({"error": "declined", "reason": "amount exceeds per-charge limit"}),
                402,
            )

        payment_id = f"pay_{uuid.uuid4().hex[:12]}"
        record = {
            "payment_id": payment_id,
            # 注意字段名是 txn_id，不是 transaction_id——这就是那个坑。
            "txn_id": f"TXN-{uuid.uuid4().hex[:16].upper()}",
            "amount_cents": amount,
            "card_no": card_no,
            "merchant": merchant,
            "status": "captured",
            "created_at": _now(),
        }
        charges[payment_id] = record
        by_idempotency_key[idem_key] = payment_id
        return jsonify(record), 201

    @app.get("/api/v1/charges/<payment_id>")
    def get_charge(payment_id: str):
        record = charges.get(payment_id)
        if record is None:
            return jsonify({"error": "not_found"}), 404
        return jsonify(record)

    # ------------------------------------------------------------------
    # 演示专用：模拟网关升级到 v2 后的响应形状。
    # 字段名全改了、金额变成字符串、状态码还是 200。
    # 真实集成测试能靠这个抓住「对方 API 悄悄改版」，桩和 Mock 抓不到。
    # ------------------------------------------------------------------
    @app.post("/api/v1/_drift/charges")
    def create_charge_v2_drift():
        body = request.get_json(silent=True) or {}
        return (
            jsonify(
                {
                    "id": f"ch_{uuid.uuid4().hex[:12]}",
                    "transactionId": f"TX{uuid.uuid4().hex[:10].upper()}",
                    "amount": str(body.get("amount_cents", "")),  # 故意变成字符串
                    "state": "succeeded",
                }
            ),
            200,
        )

    @app.post("/api/v1/charges/slow")
    def create_charge_slow():
        """保留的独立慢接口，方便手工验证超时。

        自动测试走的是 merchant="SLOW"，因为那里能覆盖客户端完整的
        「超时 → GatewayUnavailableError」包装逻辑。
        """
        time.sleep(1.5)
        return jsonify({"payment_id": "pay_slow", "txn_id": "TXN-SLOW",
                        "amount_cents": 100, "status": "captured"}), 201

    return app
