from copy import deepcopy
from itertools import count

import pytest

from jointfolio.engine import ROOT
from jointfolio.joint_register.service import sample
from jointfolio.lane_booking.service import quota
from jointfolio.replay_audit.contracts import (
    ACTION_SCORE_LINE,
    NEW_ESTIMATOR,
    OLD_ESTIMATOR,
)
from jointfolio.replay_audit.service import (
    audit_payload,
    prepare,
    realized_benefit,
    replay_audit,
    run_arm,
)
from jointfolio.settings import DEFAULT_BUDGET, DEFAULT_DAY, GROUPS

SNAPSHOT = DEFAULT_DAY


@pytest.fixture(scope="session")
def seeded():
    return sample(ROOT)


@pytest.fixture
def packet(seeded):
    return deepcopy(seeded)


def _observation(case_id, day, *, group=GROUPS[0], arrived=None, revision=1,
                 occupied=0, lane_min=60.0, axles=40.0, reading=40.0,
                 span_temp=20.0, design=40.0, history=4.0):
    return {
        "case_id": case_id,
        "group": group,
        "day": day,
        "arrived": day if arrived is None else arrived,
        "revision": revision,
        "clock": 40,
        "measurements": {
            "reading": reading,
            "span_temp": span_temp,
            "design": design,
            "axles": axles,
            "history": history,
            "lane_min": lane_min,
            "occupied": occupied,
        },
    }


def _outcome(case_id, available, value=4.0, occurred=True):
    return {
        "case_id": case_id,
        "available": available,
        "value": value,
        "occurred": occurred,
    }


def test_both_arms_share_snapshot_capacity_and_locks(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    new_rows = {r.case_id: r for r in audit.arms[NEW_ESTIMATOR].allocation.decisions}
    old_rows = {r.case_id: r for r in audit.arms[OLD_ESTIMATOR].allocation.decisions}
    assert set(new_rows) == set(old_rows)
    for case_id, row in new_rows.items():
        twin = old_rows[case_id]
        # 业务锁不随估法改变：同一笔单据两边同时锁定，锁定原因一致。
        assert (row.reason == "BUSINESS_LOCK") is (twin.reason == "BUSINESS_LOCK")
        # 试排用同一辆车、同一作业窗口；车时格数随估计档位变化，允许不同。
        assert row.resource == twin.resource
        assert row.calendar_day == twin.calendar_day and row.tick == twin.tick
    # 旧估法不享有新模型的可信通道，门限未过即转人工，不会自动占用车时；
    # 演练样本里旧估法基线全部低于处置分，名单为空。
    assert audit.arms[OLD_ESTIMATOR].roster == ()
    assert all(
        row.status in {"manual", "held", "monitor", "deferred"}
        for row in audit.arms[OLD_ESTIMATOR].allocation.decisions
    )
    # 两边使用同样的车时总额与组内上限。
    for arm in audit.arms.values():
        assert arm.allocation.capacity == DEFAULT_BUDGET
        assert arm.allocation.used <= DEFAULT_BUDGET
    locked = [row for row in audit.comparisons if row.locked]
    assert locked, "样本里应当存在车道已占用或许可窗口过短的业务锁单据"
    assert all(not row.new_scheduled and not row.old_scheduled for row in locked)


def test_occupied_lane_never_scheduled_even_with_highest_score(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    for arm in audit.arms.values():
        for row in arm.allocation.decisions:
            if row.reason == "BUSINESS_LOCK":
                assert row.status == "held"
    locked = [
        row for row in audit.comparisons
        if row.new_reason == "BUSINESS_LOCK" and row.old_reason == "BUSINESS_LOCK"
    ]
    assert locked, "样本里应当存在车道已占用的业务锁单据"
    assert all(not row.new_scheduled and not row.old_scheduled for row in locked)
    # 占用单即使分数最高也不进任何一边的名单。
    top = max(audit.comparisons, key=lambda row: row.new_estimate)
    if top.locked:
        assert not top.new_scheduled


def test_point_in_time_revision_does_not_leak_into_replay(packet):
    case_id = "JOINT-134-04"  # 当班候选窗口内、车道已占用的业务锁单据
    original = next(
        row for row in packet["observations"] if row["case_id"] == case_id
    )
    assert original["measurements"]["occupied"] == 1
    # 当班可见的版本：revision=1，车道已占用，构成业务锁。
    on_duty = deepcopy(original)
    on_duty["revision"] = 1
    on_duty["arrived"] = original["day"]
    visible = [
        row for row in packet["observations"] if row["case_id"] != case_id
    ]
    visible.append(on_duty)
    base = replay_audit(
        {"observations": visible, "outcomes": packet["outcomes"]},
        as_of=SNAPSHOT,
        capacity=DEFAULT_BUDGET,
    )
    # 当班之后才送达的修订（revision=2，解除占用）不能复活这笔单据。
    late = deepcopy(original)
    late["revision"] = 2
    late["arrived"] = SNAPSHOT + 5
    late["measurements"] = {**original["measurements"], "occupied": 0}
    with_late = deepcopy(visible)
    with_late.append(late)
    leaked = replay_audit(
        {"observations": with_late, "outcomes": packet["outcomes"]},
        as_of=SNAPSHOT,
        capacity=DEFAULT_BUDGET,
    )
    for arm in (NEW_ESTIMATOR, OLD_ESTIMATOR):
        assert leaked.arms[arm].digest == base.arms[arm].digest
        assert leaked.arms[arm].roster == base.arms[arm].roster
    target = next(row for row in leaked.comparisons if row.case_id == case_id)
    assert target.locked and not target.new_scheduled and not target.old_scheduled


def test_shared_roster_missing_receipt_keeps_difference(packet):
    # 把新估法名单上的回执全部延后，两边同时缺回执时差额不允许被改写。
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    roster = set(audit.arms[NEW_ESTIMATOR].roster) | set(
        audit.arms[OLD_ESTIMATOR].roster
    )
    assert roster
    delayed_outcomes = [
        row for row in packet["outcomes"] if row["case_id"] not in roster
    ]
    blind = replay_audit(
        {"observations": packet["observations"], "outcomes": delayed_outcomes},
        as_of=SNAPSHOT,
        capacity=DEFAULT_BUDGET,
    )
    for arm in (NEW_ESTIMATOR, OLD_ESTIMATOR):
        assert blind.arms[arm].roster == audit.arms[arm].roster
        assert blind.arms[arm].digest == audit.arms[arm].digest
    assert blind.net_extra_action == audit.net_extra_action
    assert all(
        benefit.closed == 0 and benefit.pending_receipt == benefit.scheduled
        for benefit in blind.benefits.values()
    )


def test_handover_benefit_splits_closed_and_pending(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    payload = audit_payload(audit)
    new_benefit = next(b for b in payload["benefits"] if b["arm"] == NEW_ESTIMATOR)
    # 当班快照下候选单都还没有结案回执：只算已结案会把新估法收益算成 0，
    # 方向被截断，所以待回执必须单列而不是偷偷并入已结案。
    assert new_benefit["scheduled"] > 0
    assert new_benefit["closed"] + new_benefit["pending_receipt"] == new_benefit[
        "scheduled"
    ]
    assert set(new_benefit["pending_case_ids"]) == set(
        audit.arms[NEW_ESTIMATOR].roster
    )
    assert payload["pending_difference_case_ids"]


def test_recompute_benefit_after_receipts_keeps_rosters_frozen(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    roster = set(audit.arms[NEW_ESTIMATOR].roster) | set(
        audit.arms[OLD_ESTIMATOR].roster
    )
    serial = count(1)
    # 新回执的确认日晚于当班快照，当班回放看不见它们；到核对日才计入收益。
    later_outcomes = list(packet["outcomes"])
    for case_id in sorted(roster):
        later_outcomes.append(
            _outcome(case_id, SNAPSHOT + 2 + next(serial) % 9, value=3.5)
        )
    later_packet = {
        "observations": packet["observations"],
        "outcomes": later_outcomes,
    }
    reference_day = SNAPSHOT + 20
    # 补到回执后按原名单重算收益：排车名单与签名保持冻结、可复现。
    updated = realized_benefit(
        audit, later_packet, reference_day=reference_day
    )
    for arm, benefit in updated.items():
        assert benefit.scheduled == len(audit.arms[arm].roster)
        assert tuple(benefit.pending_case_ids) == ()
    new_benefit = updated[NEW_ESTIMATOR]
    assert new_benefit.closed == len(audit.arms[NEW_ESTIMATOR].roster)
    assert new_benefit.realized == pytest.approx(3.5 * new_benefit.closed)
    # 用当班快照重跑完整回放：晚到回执不可见，名单与签名逐笔一致。
    rerun = replay_audit(later_packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    for arm in (NEW_ESTIMATOR, OLD_ESTIMATOR):
        assert rerun.arms[arm].roster == audit.arms[arm].roster
        assert rerun.arms[arm].digest == audit.arms[arm].digest
    assert rerun.digest == audit.digest
    # 只把核对日提前到回执到达之前：这些单据重新计入待回执，已结案收益为 0。
    early = realized_benefit(
        audit, later_packet, reference_day=SNAPSHOT
    )
    assert early[NEW_ESTIMATOR].closed == 0
    assert set(early[NEW_ESTIMATOR].pending_case_ids) == set(
        audit.arms[NEW_ESTIMATOR].roster
    )
    with pytest.raises(ValueError, match="核对日"):
        realized_benefit(audit, later_packet, reference_day=SNAPSHOT - 1)


def test_net_extra_action_counts_only_above_line_scheduled(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    payload = audit_payload(audit)
    diff = payload["difference"]
    new_only = set(diff["new_only_above_line"])
    old_only = set(diff["old_only_above_line"])
    shared = set(diff["shared_above_line"])
    assert not (new_only & old_only) and not (new_only & shared)
    assert diff["net_extra_action_cases"] == len(new_only) - len(old_only)
    for case_id in new_only:
        row = next(item for item in audit.comparisons if item.case_id == case_id)
        assert row.new_scheduled and not row.old_scheduled
        assert row.new_estimate > ACTION_SCORE_LINE


def test_roster_is_reproducible_and_order_invariant(packet):
    first = replay_audit(packet, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    shuffled = {
        "observations": list(reversed(packet["observations"])),
        "outcomes": list(reversed(packet["outcomes"])),
    }
    second = replay_audit(shuffled, as_of=SNAPSHOT, capacity=DEFAULT_BUDGET)
    assert second.digest == first.digest
    for arm in (NEW_ESTIMATOR, OLD_ESTIMATOR):
        assert second.arms[arm].roster == first.arms[arm].roster
        assert second.arms[arm].digest == first.arms[arm].digest


def test_synthetic_packet_runs_full_audit_with_closed_receipts():
    observations, outcomes = [], []
    for index in range(40):
        day = 90 + index % 30
        observations.append(
            _observation(
                f"QA-{index:02d}",
                day,
                group=GROUPS[index % 4],
                axles=60.0 + index,
                reading=35.0 + (index % 6),
            )
        )
        outcomes.append(_outcome(f"QA-{index:02d}", day + 3, value=2.0 + index % 5))
    bundle = {"observations": observations, "outcomes": outcomes}
    audit = replay_audit(bundle, as_of=SNAPSHOT, capacity=8)
    payload = audit_payload(audit)
    for arm in (NEW_ESTIMATOR, OLD_ESTIMATOR):
        assert payload["estimators"][arm]["roster"] == list(audit.arms[arm].roster)
    for benefit in audit.benefits.values():
        assert benefit.closed <= benefit.scheduled
        assert benefit.closed + benefit.pending_receipt == benefit.scheduled


def test_occupied_case_is_never_rostered_even_when_it_would_rank_first():
    # 真实样本里分数第二高的单据是业务锁：分再高，车道已占用就不进任何名单。
    seeded_audit = replay_audit(
        sample(ROOT), as_of=SNAPSHOT, capacity=DEFAULT_BUDGET
    )
    locked = [row for row in seeded_audit.comparisons if row.locked]
    assert locked
    top_locked = max(locked, key=lambda row: row.new_estimate)
    assert top_locked.new_estimate > ACTION_SCORE_LINE
    assert not top_locked.new_scheduled and not top_locked.old_scheduled
    ranking = sorted(seeded_audit.comparisons, key=lambda row: -row.new_estimate)
    rank_position = next(
        index
        for index, row in enumerate(ranking)
        if row.case_id == top_locked.case_id
    )
    assert rank_position <= 2  # 全场前三的高分单，占用即不排
    # 合成数据再验一次：极端读数 + 车道占用，业务锁在两个估法下同时生效。
    observations = [
        _observation(
            "QA-TOP-LOCK",
            140,
            group=GROUPS[0],
            reading=79.0,
            design=25.0,
            axles=30.0,
            lane_min=80.0,
            occupied=1,
        )
    ]
    outcomes = []
    for index in range(30):
        observations.append(
            _observation(
                f"QA-PLAIN-{index:02d}",
                133 + index % 10,
                group=GROUPS[index % 4],
                reading=40.0,
                design=40.0,
                axles=50.0,
            )
        )
        outcomes.append(
            _outcome(f"QA-PLAIN-{index:02d}", 133 + index % 10 + 2, value=2.0)
        )
    audit = replay_audit(
        {"observations": observations, "outcomes": outcomes},
        as_of=SNAPSHOT,
        capacity=10,
    )
    target = next(row for row in audit.comparisons if row.case_id == "QA-TOP-LOCK")
    assert target.locked and not target.new_scheduled and not target.old_scheduled
    for arm in audit.arms.values():
        assert "QA-TOP-LOCK" not in arm.roster


def test_prepare_rejects_bad_quota(packet):
    with pytest.raises(ValueError, match="额度"):
        prepare(packet, SNAPSHOT, 101)
    assert quota(0) == 0


def test_run_arm_rejects_unknown_estimator(packet):
    prepared = prepare(packet, SNAPSHOT, DEFAULT_BUDGET)
    with pytest.raises(ValueError, match="新估法或旧估法"):
        run_arm(prepared, "guesswork")


def test_zero_capacity_holds_locks_and_schedules_nothing(packet):
    audit = replay_audit(packet, as_of=SNAPSHOT, capacity=0)
    for arm in audit.arms.values():
        assert arm.roster == () and arm.action_line_roster == ()
        assert arm.allocation.used == 0
        assert any(
            row.reason == "BUSINESS_LOCK"
            for row in arm.allocation.decisions
        )
    assert audit.net_extra_action == 0
