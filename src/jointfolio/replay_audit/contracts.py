from dataclasses import dataclass, field

from ..lane_booking.contracts import Allocation

NEW_ESTIMATOR = "trained"
OLD_ESTIMATOR = "incumbent"
ARM_NAMES = (NEW_ESTIMATOR, OLD_ESTIMATOR)
ACTION_SCORE_LINE = 1.7
ARM_LABELS = {
    NEW_ESTIMATOR: "新估法（稳健斜率拟合）",
    OLD_ESTIMATOR: "旧估法（分组基线）",
}


@dataclass(frozen=True)
class ArmResult:
    """同一套车时与业务锁下，一种估法排出的名单。"""

    estimator: str
    allocation: Allocation
    roster: tuple[str, ...]
    action_line_roster: tuple[str, ...]
    digest: str


@dataclass(frozen=True)
class CaseComparison:
    case_id: str
    group: str
    new_estimate: float
    old_estimate: float
    new_status: str
    old_status: str
    new_reason: str
    old_reason: str
    locked: bool
    above_action_line: bool
    new_scheduled: bool
    old_scheduled: bool
    closed: bool
    available: int | None
    actual: float | None
    occurred: bool
    membership: str


@dataclass(frozen=True)
class Benefit:
    """已结案收益只统计回执可见的排入单，未结案单列，避免方向被截断。"""

    arm: str
    scheduled: int
    closed: int
    pending_receipt: int
    realized: float
    realized_occurred: float
    pending_case_ids: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ReplayAudit:
    as_of: int
    capacity: int
    arms: dict[str, ArmResult]
    comparisons: tuple[CaseComparison, ...]
    benefits: dict[str, Benefit]
    net_extra_action: int
    roster_overlap: int
    pending_difference_case_ids: tuple[str, ...]
    digest: str
