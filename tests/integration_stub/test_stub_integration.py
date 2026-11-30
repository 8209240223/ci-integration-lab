"""阶段 2：手写桩集成测试。

它证明的事情，正好是单元测试证明不了的：
  - 业务层和仓储/网关之间**真的能接上**（签名、返回类型、异常类型都对得上）
  - 依赖是**有状态**的：付完款之后余额真的变了，这不靠断言调用次数，
    而是真的去问一次余额。

它仍然证明不了的：真实 HTTP 传输、真实 SQL、真实并发。
"""

from __future__ import annotations

import pytest

from src.card.service import CampusCardService
from src.contracts import (
    AccountNotFoundError,
    AccountRepository,
    GatewayDeclinedError,
    InsufficientBalanceError,
    PaymentGateway,
    PaymentReconciliationRequired,
    Role,
)
from stub.stub_gateway import StubGateway
from stub.stub_repo import StubAccountRepo


class TestStubContract:
    """先验「桩和真实实现的接口是否一致」——这是阶段 2 最核心的价值。"""

    def test_stub_gateway_satisfies_protocol(self, stub_gateway: StubGateway):
        # runtime_checkable 的 Protocol 可以这样直接 isinstance 检查。
        assert isinstance(stub_gateway, PaymentGateway)

    def test_stub_repo_satisfies_protocol(self, stub_repo: StubAccountRepo):
        assert isinstance(stub_repo, AccountRepository)

    def test_stub_charge_returns_the_same_shape_as_real(self, stub_gateway: StubGateway):
        result = stub_gateway.charge(
            card_no="S1", amount_cents=100, merchant="m", idempotency_key="k1",
        )
        # 字段全、类型对，业务层拿真实实现时不会因为少一个属性而 AttributeError。
        assert result.payment_id.startswith("stub_pay_")
        assert result.txn_id.startswith("STUB-TXN-")
        assert result.amount_cents == 100
        assert result.status == "captured"
        assert result.created_at


class TestStatefulStub:
    """这一组用例是「桩有状态 vs Mock 无状态」的直接证据。"""

    def test_balance_really_changes_after_payment(self, stub_service, stub_repo, stub_gateway):
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)

        receipt = stub_service.pay("S2024001", 10_000, "第一食堂", "idem-1")

        # 关键断言：不是问 Mock「你被调了几次」，而是真的再查一次余额。
        assert stub_repo.balance("S2024001") == 11_500
        assert receipt.balance_after_cents == 11_500
        # 桩自己的状态也变了：它记下了这次扣款。
        assert stub_gateway.total_charged_cents() == 8_500
        assert len(stub_gateway.charged) == 1

    def test_second_payment_accumulates(self, stub_service, stub_repo, stub_gateway):
        """同一张卡连付两笔。Mock 断言不了「两笔累加后的余额」，
        因为 Mock 不维护账户状态；桩能。"""
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)

        stub_service.pay("S2024001", 1_000, "食堂", "idem-a")
        stub_service.pay("S2024001", 1_000, "超市", "idem-b")

        # 1000 分原价，学生 9 折 = 900 分；两笔共 1800。
        assert stub_repo.balance("S2024001") == 20_000 - 1_800
        assert stub_gateway.total_charged_cents() == 1_800
        assert [c["merchant"] for c in stub_gateway.calls] == ["食堂", "超市"]

    def test_ledger_has_two_rows_with_real_ids(self, stub_service, stub_repo):
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)
        stub_service.pay("S2024001", 1_000, "食堂", "idem-a")
        stub_service.pay("S2024001", 2_000, "超市", "idem-b")

        entries = stub_repo.list_ledger("S2024001")
        assert [e.id for e in entries] == [1, 2]
        assert [e.merchant for e in entries] == ["食堂", "超市"]
        # 流水里的余额快照要能串成一条链：后一条 = 前一条 + 本条变动。
        assert entries[0].balance_after_cents == 20_000 - 900
        assert entries[1].balance_after_cents == entries[0].balance_after_cents - 1_800


class TestStubFailurePaths:
    """桩能配置失败，用来验「依赖坏了，业务层怎么表现」。"""

    def test_gateway_decline_leaves_balance_untouched(self, stub_repo):
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)
        declining = StubGateway(decline=True)
        service = CampusCardService(repo=stub_repo, gateway=declining)

        with pytest.raises(GatewayDeclinedError):
            service.pay("S2024001", 1_000, "食堂", "idem-x")

        # 拒付之后余额一分不能少，也不能有流水。
        assert stub_repo.balance("S2024001") == 20_000
        assert stub_repo.list_ledger("S2024001") == []

    def test_gateway_outage_propagates_and_keeps_balance(
        self, stub_repo, stub_gateway
    ):
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)
        stub_gateway.fail_next = True
        service = CampusCardService(repo=stub_repo, gateway=stub_gateway)

        with pytest.raises(RuntimeError):
            service.pay("S2024001", 1_000, "食堂", "idem-y")

        assert stub_repo.balance("S2024001") == 20_000

    def test_insufficient_balance_blocks_before_gateway(self, stub_service, stub_repo, stub_gateway):
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 500)

        with pytest.raises(InsufficientBalanceError):
            stub_service.pay("S2024001", 10_000, "食堂", "idem-z")

        assert stub_gateway.calls == []          # 网关一次都没被调
        assert stub_repo.balance("S2024001") == 500

    def test_missing_account(self, stub_service):
        with pytest.raises(AccountNotFoundError):
            stub_service.pay("NOPE", 1_000, "食堂", "idem-w")

    def test_idempotent_replay_does_not_double_charge(
        self, stub_service, stub_repo, stub_gateway
    ):
        """同一个幂等键提交两次，第二次应命中已有流水，不重复扣款。

        注意这里走的是「应用层幂等」：业务层没有缓存，靠仓储的唯一键。
        桩仓库存了 _by_key，所以也能挡住。真实数据库靠 UNIQUE 索引挡。
        两条路径的**机制不同、现象相同**——这正是阶段 2 与阶段 3 都要测的理由。
        """
        stub_repo.create_account("S2024001", "张三", Role.STUDENT, 20_000)
        first = stub_service.pay("S2024001", 1_000, "食堂", "idem-same")

        # 仓储层幂等：直接再调一次仓储（模拟重试打到已经写过流水的情况）
        replay = stub_repo.charge(
            card_no="S2024001",
            gross_cents=1_000,
            amount_cents=900,
            merchant="食堂",
            payment_id=first.payment_id,
            txn_id=first.txn_id,
            idempotency_key="idem-same",
        )
        assert replay.id == first.ledger_id
        assert stub_repo.balance("S2024001") == 20_000 - 900


class TestStubRepoDirectly:
    """直接测仓储桩本身：它是阶段 3 真实仓储的「预期行为说明书」。"""

    def test_recharge_then_balance(self, stub_repo: StubAccountRepo):
        stub_repo.create_account("S1", "张三", Role.STUDENT, 0)
        stub_repo.recharge("S1", 5_000, "rc-1")
        assert stub_repo.balance("S1") == 5_000

    def test_duplicate_card_no_rejected(self, stub_repo: StubAccountRepo):
        from src.contracts import AccountExistsError

        stub_repo.create_account("S1", "张三", Role.STUDENT, 0)
        with pytest.raises(AccountExistsError):
            stub_repo.create_account("S1", "张三", Role.STUDENT, 0)

    def test_charge_cannot_go_negative(self, stub_repo: StubAccountRepo):
        stub_repo.create_account("S1", "张三", Role.STUDENT, 100)
        with pytest.raises(InsufficientBalanceError):
            stub_repo.charge("S1", 200, 200, "m", "p", "t", "k")
        assert stub_repo.balance("S1") == 100

    def test_frozen_account_rejected(self, stub_repo: StubAccountRepo):
        from src.contracts import Account, AccountFrozenError

        stub_repo.create_account("S1", "张三", Role.STUDENT, 1_000)
        stub_repo.accounts["S1"] = Account(
            card_no="S1", owner="张三", role=Role.STUDENT,
            balance_cents=1_000, status="frozen",
        )
        with pytest.raises(AccountFrozenError):
            stub_repo.charge("S1", 100, 100, "m", "p", "t", "k")

    def test_recharge_is_idempotent(self, stub_repo: StubAccountRepo):
        stub_repo.create_account("S1", "张三", Role.STUDENT, 0)
        a = stub_repo.recharge("S1", 1_000, "same-key")
        b = stub_repo.recharge("S1", 1_000, "same-key")
        assert a.id == b.id
        assert stub_repo.balance("S1") == 1_000


class TestStubCannotCatch:
    """反面用例：明确记录「桩验不到什么」，作为阶段 3 存在的理由。"""

    def test_stub_returns_object_not_json(self, stub_gateway: StubGateway):
        """桩直接返回 ChargeResult 对象，压根没有 JSON 编解码这一步。

        所以无论真实网关的字段名是 txn_id 还是 transaction_id，
        桩这一层都永远看不出差别——这就是那个坑只有在阶段 3 才会暴露的机制。
        """
        result = stub_gateway.charge(
            card_no="S1", amount_cents=100, merchant="m", idempotency_key="k",
        )
        # 桩返回的对象上一定有 txn_id，因为它是 Python 对象，不存在「少字段」。
        assert result.txn_id
        # 而且没有任何网络、没有序列化。
        assert not isinstance(result, dict)
