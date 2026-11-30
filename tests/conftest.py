"""测试公共夹具。

分三档，和三个阶段一一对应：
  - in_memory_service：Mock 版（给单元测试用，也可以被其他阶段借用）
  - stub_service：手写桩版（给阶段 2 用）
  - real_service：真实 HTTP 网关 + SQLite 文件（给阶段 3 / e2e 用）

真实服务这一档用 session 作用域，是因为起进程要 0.3~1 秒；
每跑一个用例起一次会让阶段 3 慢到没有人愿意跑——这正好对应
课件里「集成测试慢，所以更要分层、按频率分开跑」的说法。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest

from fake_services.launcher import RunningGateway, start_gateway
from src.card.service import CampusCardService
from src.gateway.http_gateway import HttpPaymentGateway
from src.account.sqlite_repo import SqliteAccountRepository
from src.contracts import ChargeResult, Role
from stub.stub_gateway import StubGateway
from stub.stub_repo import StubAccountRepo


# ---------------------------------------------------------------------------
# 阶段 1：Mock
# ---------------------------------------------------------------------------
@pytest.fixture
def mock_gateway() -> Mock:
    """一个严格点的 Mock：明确指定返回值，避免「随便返回个 Mock 对象」蒙混过关。

    spec= 不是装饰，它会让 Mock 在调用不存在的方法时直接报错——
    这是 Mock 唯一能帮你发现「方法名写错」的地方，别省。
    """
    gateway = Mock(name="PaymentGateway")
    gateway.charge.return_value = ChargeResult(
        payment_id="mock_pay_1",
        txn_id="MOCK-TXN-1",
        amount_cents=0,
        status="captured",
        created_at="2026-01-01T00:00:00+00:00",
    )
    return gateway


@pytest.fixture
def mock_repo() -> Mock:
    """仓储 Mock。默认行为在具体用例里按需铺（side_effect / return_value）。"""
    repo = Mock(name="AccountRepository")
    repo.get_account.return_value = None
    return repo


# ---------------------------------------------------------------------------
# 阶段 2：手写桩
# ---------------------------------------------------------------------------
@pytest.fixture
def stub_repo() -> StubAccountRepo:
    return StubAccountRepo()


@pytest.fixture
def stub_gateway() -> StubGateway:
    return StubGateway()


@pytest.fixture
def stub_service(stub_repo: StubAccountRepo, stub_gateway: StubGateway) -> CampusCardService:
    return CampusCardService(repo=stub_repo, gateway=stub_gateway)


# ---------------------------------------------------------------------------
# 阶段 3 / e2e：真实依赖
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def gateway_process(tmp_path_factory: pytest.TempPathFactory) -> RunningGateway:
    """整个测试会话只起一次网关进程。

    用 session 作用域是一个有意的取舍：服务本身是无状态的（每次扣款独立），
    所以会话级复用不会让用例互相污染；而每个用例都重启一次，
    光进程启动就能把阶段 3 从 3 秒拖到 60 秒。
    """
    work_dir = tmp_path_factory.mktemp("gateway")
    gateway = start_gateway(work_dir)
    yield gateway
    gateway.stop()


@pytest.fixture
def real_db(tmp_path: Path) -> SqliteAccountRepository:
    """每个用例一个独立的 SQLite 文件，用完自动删（tmp_path 由 pytest 清理）。"""
    repo = SqliteAccountRepository(tmp_path / "campus_card.db")
    yield repo
    repo.close()


@pytest.fixture
def real_service(
    gateway_process: RunningGateway,
    real_db: SqliteAccountRepository,
) -> CampusCardService:
    gateway = HttpPaymentGateway(gateway_process.base_url, timeout=5.0)
    yield CampusCardService(repo=real_db, gateway=gateway)
    gateway.close()


@pytest.fixture
def seeded_account(real_db: SqliteAccountRepository):
    """一个学生账户，余额 200 元。多数阶段 3 用例从这里起步。"""
    account = real_db.create_account("S2024001", "张三", Role.STUDENT, 20_000)
    return account


# ---------------------------------------------------------------------------
# 调试辅助：直接读 SQLite 的原始行，绕过仓储
# ---------------------------------------------------------------------------
@pytest.fixture
def raw_db(tmp_path: Path):
    """返回一个函数，给定 db 路径就直接查 SQL。

    为什么要绕过仓储查库：如果只通过仓储断言，仓储自己写错了（比如流水写进
    另一张表）你永远发现不了。直接用原始 SQL 查，才是「真的落库了」的证据。
    """

    def _query(db_path: Path | str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    return _query
