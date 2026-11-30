"""折扣计算：纯函数，不碰数据库、不碰网络。

这是整个系统里最适合用单元测试覆盖的部分：给定输入必得输出，
没有外部依赖，跑一万个用例也只要几十毫秒。
"""

from __future__ import annotations

from dataclasses import dataclass

from src.contracts import Role, ValidationError

# 折扣率用「基点」表示（1 bp = 0.01%），10000 bp = 不打折。
# 用整数存折扣率，是为了让金额计算全程留在整数域，不引入浮点误差。
ROLE_RATE_BP: dict[Role, int] = {
    Role.STUDENT: 9000,   # 9 折
    Role.TEACHER: 8000,   # 8 折
    Role.REGULAR: 10000,  # 原价
}

# 单笔原价满 100 元（10000 分）立减 5 元（500 分）。
# 门槛按「折扣前原价」判断，这一点在测试里专门钉死，免得以后改成折后价没人发现。
REBATE_THRESHOLD_CENTS = 10_000
REBATE_CENTS = 500

# 单笔最低收 1 分：学生 9 折后可能算出 0 分，0 元单在账务上是异常的。
MIN_CHARGE_CENTS = 1

# 单笔上限 5000 元，防止误操作。
MAX_CHARGE_CENTS = 500_000


@dataclass(frozen=True)
class Quote:
    """一次报价的完整结果，把所有中间量都留下，方便测试逐项断言。"""

    gross_cents: int        # 原价
    rate_bp: int            # 使用的折扣率
    discounted_cents: int   # 打完角色折扣后的金额
    rebate_cents: int       # 满减金额
    payable_cents: int      # 最终应付

    @property
    def saved_cents(self) -> int:
        """一共省了多少钱。"""
        return self.gross_cents - self.payable_cents


def role_rate_bp(role: Role) -> int:
    """查折扣率。传进来的 role 可能是字符串，先归一化。"""
    try:
        normalized = Role(role)
    except ValueError as exc:
        raise ValidationError(f"未知的身份类型: {role!r}") from exc
    return ROLE_RATE_BP[normalized]


def validate_gross(gross_cents: int) -> int:
    """金额入参校验。bool 是 int 的子类，先挡掉。"""
    if isinstance(gross_cents, bool) or not isinstance(gross_cents, int):
        raise ValidationError(f"金额必须是整数分，收到: {gross_cents!r}")
    if gross_cents <= 0:
        raise ValidationError(f"金额必须大于 0，收到: {gross_cents}")
    if gross_cents > MAX_CHARGE_CENTS:
        raise ValidationError(
            f"单笔金额不能超过 {MAX_CHARGE_CENTS} 分，收到: {gross_cents}"
        )
    return gross_cents


def quote(gross_cents: int, role: Role) -> Quote:
    """算一次应付金额。

    计算顺序固定：先按身份打折（向下取整到分），再判断是否满减，最后兜底最低 1 分。
    顺序不能换——先满减再打折的结果会不一样，测试里有专门用例钉住这个顺序。
    """
    validate_gross(gross_cents)
    rate_bp = role_rate_bp(role)

    # 整数除法天然向下取整：9999 * 9000 // 10000 = 8999，不会出现 8999.1 这种小数。
    discounted = gross_cents * rate_bp // 10_000

    rebate = REBATE_CENTS if gross_cents >= REBATE_THRESHOLD_CENTS else 0
    payable = discounted - rebate
    if payable < MIN_CHARGE_CENTS:
        payable = MIN_CHARGE_CENTS
    # 满减叠加折扣后理论上不会超过原价，这里只是兜底，避免配置写错时多收钱。
    if payable > gross_cents:
        payable = gross_cents

    return Quote(
        gross_cents=gross_cents,
        rate_bp=rate_bp,
        discounted_cents=discounted,
        rebate_cents=rebate,
        payable_cents=payable,
    )
