"""手写桩：账户仓储的内存版。

为什么需要它：真实仓储要落盘、要建表、要起连接。阶段 2 想验的是
「业务层调仓储的参数对不对、返回的数据能不能接上」，而不是 SQL 本身。
用一个内存实现顶掉数据库，就能在毫秒级跑完，同时保留「有状态」这个关键性质。

和真实实现的差异（阶段 3 要补的就是这些）：
  - 没有事务、没有唯一索引，并发下不保证
  - 不校验 SQL 约束，余额可能被扣成负数（这里刻意用同样的条件更新模拟一下）
  - 不落盘，进程一退什么都没了
"""

from __future__ import annotations

from datetime import datetime, timezone

from src.contracts import (
    Account,
    AccountExistsError,
    AccountFrozenError,
    AccountNotFoundError,
    InsufficientBalanceError,
    LedgerEntry,
    Role,
    ValidationError,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StubAccountRepo:
    """实现 contracts.AccountRepository 协议。"""

    def __init__(self) -> None:
        self.accounts: dict[str, Account] = {}
        self.ledger: list[LedgerEntry] = []
        self._by_key: dict[str, LedgerEntry] = {}
        self._next_id = 1
        # 记下所有「被调用过的方法名」，阶段 2 用它验证服务确实走了预期的路径。
        self.call_log: list[str] = []

    # ------------------------------------------------------------------
    def create_account(
        self,
        card_no: str,
        owner: str,
        role: Role,
        initial_cents: int = 0,
    ) -> Account:
        self.call_log.append("create_account")
        if not card_no:
            raise ValidationError("卡号不能为空")
        if initial_cents < 0:
            raise ValidationError(f"初始余额不能为负: {initial_cents}")
        if card_no in self.accounts:
            raise AccountExistsError(f"卡号已存在: {card_no}")

        account = Account(
            card_no=card_no,
            owner=owner,
            role=Role(role),
            balance_cents=initial_cents,
            status="active",
        )
        self.accounts[card_no] = account
        return account

    def get_account(self, card_no: str) -> Account | None:
        self.call_log.append("get_account")
        return self.accounts.get(card_no)

    def balance(self, card_no: str) -> int:
        self.call_log.append("balance")
        account = self.accounts.get(card_no)
        if account is None:
            raise AccountNotFoundError(f"卡号不存在: {card_no}")
        return account.balance_cents

    # ------------------------------------------------------------------
    def recharge(
        self,
        card_no: str,
        amount_cents: int,
        idempotency_key: str,
    ) -> LedgerEntry:
        self.call_log.append("recharge")
        if amount_cents <= 0:
            raise ValidationError(f"充值金额必须大于 0: {amount_cents}")
        if idempotency_key in self._by_key:
            return self._by_key[idempotency_key]

        account = self._require_active(card_no)
        new_balance = account.balance_cents + amount_cents
        self.accounts[card_no] = Account(
            card_no=account.card_no,
            owner=account.owner,
            role=account.role,
            balance_cents=new_balance,
            status=account.status,
        )
        return self._record(
            card_no=card_no,
            kind="recharge",
            gross_cents=amount_cents,
            amount_cents=amount_cents,
            merchant="",
            payment_id="",
            txn_id="",
            idempotency_key=idempotency_key,
            balance_after=new_balance,
        )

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
        self.call_log.append("charge")
        if amount_cents <= 0:
            raise ValidationError(f"扣款金额必须大于 0: {amount_cents}")
        if idempotency_key in self._by_key:
            return self._by_key[idempotency_key]

        account = self._require_active(card_no)
        if account.balance_cents < amount_cents:
            # 和真实实现同样的语义：余额不够直接拒绝，不允许扣成负数。
            raise InsufficientBalanceError(
                f"余额不足：需要 {amount_cents} 分，实际 {account.balance_cents} 分"
            )

        new_balance = account.balance_cents - amount_cents
        self.accounts[card_no] = Account(
            card_no=account.card_no,
            owner=account.owner,
            role=account.role,
            balance_cents=new_balance,
            status=account.status,
        )
        return self._record(
            card_no=card_no,
            kind="payment",
            gross_cents=gross_cents,
            amount_cents=-amount_cents,
            merchant=merchant,
            payment_id=payment_id,
            txn_id=txn_id,
            idempotency_key=idempotency_key,
            balance_after=new_balance,
        )

    # ------------------------------------------------------------------
    def find_ledger(self, idempotency_key: str) -> LedgerEntry | None:
        self.call_log.append("find_ledger")
        return self._by_key.get(idempotency_key)

    def list_ledger(self, card_no: str) -> list[LedgerEntry]:
        self.call_log.append("list_ledger")
        return [e for e in self.ledger if e.card_no == card_no]

    # ------------------------------------------------------------------
    def _require_active(self, card_no: str) -> Account:
        account = self.accounts.get(card_no)
        if account is None:
            raise AccountNotFoundError(f"卡号不存在: {card_no}")
        if account.status != "active":
            raise AccountFrozenError(f"卡号已冻结: {card_no}")
        return account

    def _record(
        self,
        *,
        card_no: str,
        kind: str,
        gross_cents: int,
        amount_cents: int,
        merchant: str,
        payment_id: str,
        txn_id: str,
        idempotency_key: str,
        balance_after: int,
    ) -> LedgerEntry:
        entry = LedgerEntry(
            id=self._next_id,
            card_no=card_no,
            kind=kind,
            gross_cents=gross_cents,
            amount_cents=amount_cents,
            merchant=merchant,
            payment_id=payment_id,
            txn_id=txn_id,
            idempotency_key=idempotency_key,
            balance_after_cents=balance_after,
            created_at=_now(),
        )
        self._next_id += 1
        self.ledger.append(entry)
        self._by_key[idempotency_key] = entry
        return entry
