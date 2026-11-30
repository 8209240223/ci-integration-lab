"""校园卡结算系统的「契约层」。

这里放两类东西：
1. 数据结构：账户、流水、支付结果、小票。它们同时被业务代码、桩、真实实现和测试使用。
2. 依赖接口（Protocol）：CampusCardService 只认这两个接口，不认具体实现。
   单元测试用 Mock 顶替，阶段 2 用手写桩顶替，阶段 3 换成真实实现——
   三种替身能互换，靠的就是这里的签名完全一致。

金额一律用「分」的整数表示，全程不出现 float，避免 0.1 + 0.2 这类浮点误差。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable


class Role(str, Enum):
    """持卡人身份，决定折扣率。"""

    STUDENT = "student"   # 学生：9 折
    TEACHER = "teacher"   # 教师：8 折
    REGULAR = "regular"   # 普通：原价


# --------------------------------------------------------------------------
# 异常：全部继承 CampusCardError，调用方可以只捕获这一个基类
# --------------------------------------------------------------------------


class CampusCardError(Exception):
    """业务异常基类。"""


class ValidationError(CampusCardError):
    """入参不合法，比如金额为 0、卡号为空。"""


class AccountNotFoundError(CampusCardError):
    """校园卡不存在。"""


class AccountExistsError(CampusCardError):
    """重复开卡。"""


class AccountFrozenError(CampusCardError):
    """卡被冻结，不能交易。"""


class InsufficientBalanceError(CampusCardError):
    """余额不足。"""


class IdempotencyConflictError(CampusCardError):
    """同一个幂等键被并发写入了两次，数据库唯一约束挡下来的。"""


class GatewayError(CampusCardError):
    """支付网关返回了非预期结果。"""


class GatewayDeclinedError(GatewayError):
    """网关明确拒付，比如卡片被风控。"""


class GatewayUnavailableError(GatewayError):
    """网关连不上、超时。"""


class PaymentReconciliationRequired(CampusCardError):
    """网关已扣款但本地扣余额失败，需要人工对账。

    真实系统里这条链路的正确做法是「先冻结额度、再扣款、最后结算」，
    本实验为了把三个测试阶段讲清楚，简化成「先扣网关、再扣余额」，
    这条异常就是简化带来的代价，已在 README 的已知局限里写明。
    """


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """一个校园卡账户。balance_cents 是当前余额（单位：分）。"""

    card_no: str
    owner: str
    role: Role
    balance_cents: int
    status: str = "active"   # active / frozen


@dataclass(frozen=True)
class LedgerEntry:
    """一条交易流水。

    amount_cents 是「对余额的实际影响」：充值为正，支付为负。
    gross_cents 是折扣前的原价，只有支付才有意义。
    payment_id / txn_id 来自支付网关：payment_id 是网关的支付单号，
    txn_id 是网关侧的清算流水号，两者用途不同（对账用 payment_id，清算用 txn_id）。
    """

    card_no: str
    kind: str                 # recharge / payment
    gross_cents: int
    amount_cents: int
    merchant: str
    payment_id: str
    txn_id: str
    idempotency_key: str
    balance_after_cents: int
    created_at: str
    id: int | None = None


@dataclass(frozen=True)
class ChargeResult:
    """网关扣款成功后返回的结果。"""

    payment_id: str
    txn_id: str
    amount_cents: int
    status: str = "captured"
    created_at: str = ""


@dataclass(frozen=True)
class PaymentReceipt:
    """给用户/前台看的小票，业务层组装。"""

    card_no: str
    gross_cents: int
    payable_cents: int
    saved_cents: int
    balance_after_cents: int
    payment_id: str
    txn_id: str
    ledger_id: int | None


# --------------------------------------------------------------------------
# 依赖接口
# --------------------------------------------------------------------------


@runtime_checkable
class PaymentGateway(Protocol):
    """外部支付网关。真实实现走 HTTP，桩实现走内存。"""

    def charge(
        self,
        *,
        card_no: str,
        amount_cents: int,
        merchant: str,
        idempotency_key: str,
    ) -> ChargeResult:
        """请求扣款。成功返回 ChargeResult，失败抛 GatewayError 的子类。"""
        ...


@runtime_checkable
class AccountRepository(Protocol):
    """账户仓储。真实实现是 SQLite，桩实现是内存字典。

    注意 charge / recharge 这两个方法都把「改余额」和「写流水」放在一次
    原子操作里完成，不允许调用方自己拼两步——否则扣了钱没记账、或记了账
    没扣钱，对账就永远对不上。
    """

    def create_account(
        self,
        card_no: str,
        owner: str,
        role: Role,
        initial_cents: int = 0,
    ) -> Account:
        ...

    def get_account(self, card_no: str) -> Account | None:
        ...

    def recharge(
        self,
        card_no: str,
        amount_cents: int,
        idempotency_key: str,
    ) -> LedgerEntry:
        ...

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
        ...

    def find_ledger(self, idempotency_key: str) -> LedgerEntry | None:
        ...

    def list_ledger(self, card_no: str) -> list[LedgerEntry]:
        ...

    def balance(self, card_no: str) -> int:
        ...
