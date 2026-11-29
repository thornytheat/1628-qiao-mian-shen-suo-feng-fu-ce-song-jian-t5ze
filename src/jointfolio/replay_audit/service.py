from collections import Counter
from dataclasses import replace
from math import fsum

from ..inspector_sheet.reconcile import canonical, digest
from ..joint_register.service import known_labels, sample, stage
from ..joint_sen_fit.service import fit
from ..lane_booking.domain import project_request, resource_limit
from ..lane_booking.local_context import context
from ..lane_booking.operations import operational_check
from ..lane_booking.service import allocate_requests, quota
from ..surface_regimes.service import decide, review
from ..thermal_alignment.service import encode, learn_bank
from ..bridge_residuals.service import backcheck, score_card, split
from ..settings import CRITICAL_FIELDS, FIELD_BOUNDS
from .contracts import (
    ACTION_SCORE_LINE,
    ARM_NAMES,
    ArmResult,
    Benefit,
    CaseComparison,
    NEW_ESTIMATOR,
    OLD_ESTIMATOR,
    ReplayAudit,
)


def prepare(packet, as_of, capacity):
    """当班可见版本的共享前置：同一快照、同一车时，两边不得各取各的数据。"""
    capacity = quota(capacity)
    intake = stage(packet, as_of)
    bounds = split(as_of)
    training_snapshot = stage(packet, bounds.train_before - 1)
    bank = learn_bank(training_snapshot.observations, bounds.train_before)
    signals = [encode(row, bank) for row in intake.observations]
    history = [encode(row, bank) for row in training_snapshot.observations]
    model = fit(history, known_labels(training_snapshot, bounds.train_before - 1))
    assessment = backcheck(signals, intake, bounds, model)
    # 候选只取快照日之前已入账的单据；晚于当班的修订在 stage 已被时点裁决挡掉。
    ready = [
        item for item in signals if bounds.validate_before <= item.record.day <= as_of
    ]
    shifts = review(history, ready)
    current_groups, historic_groups = {}, {}
    for row in ready:
        current_groups.setdefault(row.record.group, []).append(row)
    for row in history:
        historic_groups.setdefault(row.record.group, []).append(row)
    # 与生产引擎同构的当班裁决：可信门限之后再叠加业务复核与相邻占用否决，
    # 新旧两边共享这同一套门限，差异只保留在估法本身。
    gates = {}
    for signal in ready:
        rules = decide(signal, shifts, assessment.test_passed, history)
        card = score_card(model, assessment, signal)
        fields = signal.record.reported
        filled = {
            key: (max(lo, 0.0) if key in CRITICAL_FIELDS else (lo + hi) / 2)
            if fields.get(key) is None
            else fields[key]
            for key, (lo, hi) in FIELD_BOUNDS.items()
        }
        operative_score = card.estimate if rules.allowed else card.prior
        operating = operational_check(filled, operative_score)
        local = context(
            signal,
            current_groups[signal.record.group],
            historic_groups.get(signal.record.group, []),
            operative_score,
        )
        if rules.allowed and (operating["requires_operator"] or local["decision"]):
            rules = replace(
                rules,
                allowed=False,
                reasons=tuple(
                    note for note in (operating["reason"], local["decision"]) if note
                ),
                source="incumbent",
            )
        gates[signal.record.case_id] = rules
    return {
        "intake": intake,
        "bounds": bounds,
        "bank": bank,
        "signals": signals,
        "history": history,
        "model": model,
        "assessment": assessment,
        "ready": ready,
        "shifts": shifts,
        "gates": gates,
        "capacity": capacity,
    }


def _arm_requests(prepared, estimator):
    """用同一份候选、同一套业务锁构造指定估法的派单队列。"""
    assessment = prepared["assessment"]
    as_of = prepared["bounds"].snapshot
    requests = []
    for signal in prepared["ready"]:
        card = score_card(prepared["model"], assessment, signal)
        rules = prepared["gates"][signal.record.case_id]
        if estimator == OLD_ESTIMATOR:
            # 旧估法不走新模型的可信通道，统一回退到分组基线；
            # 门限未过的单据同样进入人工复核，两边只换估法、不换裁决规则。
            rules = replace(rules, allowed=False, source="incumbent")
        calendar_day = as_of + 1 + (signal.record.day - as_of + 11) // 3
        requests.append(project_request(card, rules, calendar_day))
    return requests


def run_arm(prepared, estimator):
    if estimator not in ARM_NAMES:
        raise ValueError("回放核验只接受新估法或旧估法")
    requests = _arm_requests(prepared, estimator)
    allocation = allocate_requests(requests, prepared["capacity"])
    roster = tuple(
        row.case_id
        for row in allocation.decisions
        if row.status == "allocated"
    )
    # 超出处置线：处置分 = max(0, 估计 - 1.7) * 车时系数；门槛即估计 1.7mm。
    action_line = tuple(
        row.case_id
        for row in allocation.decisions
        if row.status == "allocated" and row.estimate > ACTION_SCORE_LINE
    )
    signature = canonical(
        {
            "estimator": estimator,
            "as_of": prepared["bounds"].snapshot,
            "capacity": prepared["capacity"],
            "roster": list(roster),
            "resource_limit": resource_limit(prepared["capacity"]),
        }
    )
    return ArmResult(
        estimator, allocation, roster, action_line, digest(signature)
    )


def _membership(in_new, in_old):
    if in_new and in_old:
        return "both"
    if in_new:
        return "new_only"
    if in_old:
        return "old_only"
    return "neither"


def compare_cases(prepared, arms):
    intake = prepared["intake"]
    as_of = prepared["bounds"].snapshot
    labels = known_labels(intake, as_of)
    by_arm = {
        arm: {row.case_id: row for row in result.allocation.decisions}
        for arm, result in arms.items()
    }
    rows = []
    for signal in prepared["ready"]:
        case_id = signal.record.case_id
        new_row = by_arm[NEW_ESTIMATOR][case_id]
        old_row = by_arm[OLD_ESTIMATOR][case_id]
        outcome = labels.get(case_id)
        in_new = new_row.status == "allocated"
        in_old = old_row.status == "allocated"
        rows.append(
            CaseComparison(
                case_id=case_id,
                group=signal.record.group,
                new_estimate=new_row.estimate,
                old_estimate=old_row.estimate,
                new_status=new_row.status,
                old_status=old_row.status,
                new_reason=new_row.reason,
                old_reason=old_row.reason,
                locked=new_row.reason == "BUSINESS_LOCK"
                and old_row.reason == "BUSINESS_LOCK",
                above_action_line=max(new_row.estimate, old_row.estimate)
                > ACTION_SCORE_LINE,
                new_scheduled=in_new,
                old_scheduled=in_old,
                closed=outcome is not None,
                available=None if outcome is None else outcome.available,
                actual=None if outcome is None else outcome.value,
                occurred=True if outcome is None else outcome.occurred,
                membership=_membership(in_new, in_old),
            )
        )
    return tuple(sorted(rows, key=lambda row: row.case_id))


def _benefit(arm, comparisons):
    scheduled = [row for row in comparisons if row.membership in (
        "both",
        "new_only" if arm == NEW_ESTIMATOR else "old_only",
    )]
    closed = [row for row in scheduled if row.closed]
    pending = tuple(row.case_id for row in scheduled if not row.closed)
    realized = fsum(row.actual for row in closed)
    realized_occurred = fsum(
        row.actual for row in closed if row.occurred
    )
    return Benefit(
        arm=arm,
        scheduled=len(scheduled),
        closed=len(closed),
        pending_receipt=len(pending),
        realized=round(realized, 6),
        realized_occurred=round(realized_occurred, 6),
        pending_case_ids=pending,
    )


def replay_audit(packet=None, *, as_of, capacity):
    packet = sample(_root()) if packet is None else packet
    prepared = prepare(packet, as_of, capacity)
    arms = {estimator: run_arm(prepared, estimator) for estimator in ARM_NAMES}
    comparisons = compare_cases(prepared, arms)
    benefits = {arm: _benefit(arm, comparisons) for arm in ARM_NAMES}
    new_roster = set(arms[NEW_ESTIMATOR].action_line_roster)
    old_roster = set(arms[OLD_ESTIMATOR].action_line_roster)
    pending_difference = tuple(
        row.case_id
        for row in comparisons
        if row.membership in {"new_only", "old_only"} and not row.closed
    )
    body = {
        "as_of": as_of,
        "capacity": capacity,
        "arm_digests": {arm: result.digest for arm, result in arms.items()},
        "rosters": {
            arm: list(result.roster) for arm, result in arms.items()
        },
        "action_line_rosters": {
            arm: list(result.action_line_roster) for arm, result in arms.items()
        },
        "comparisons": [row.__dict__ for row in comparisons],
        "benefits": [item.__dict__ for item in benefits.values()],
        "pending_difference_case_ids": list(pending_difference),
    }
    return ReplayAudit(
        as_of=as_of,
        capacity=capacity,
        arms=arms,
        comparisons=comparisons,
        benefits=benefits,
        net_extra_action=len(new_roster - old_roster) - len(old_roster - new_roster),
        roster_overlap=len(new_roster & old_roster),
        pending_difference_case_ids=pending_difference,
        digest=digest(body),
    )


def _root():
    from ..engine import ROOT

    return ROOT


def realized_benefit(audit: ReplayAudit, packet, *, reference_day):
    """回执补齐后按原名单重算收益；两份排车名单保持冻结、可复现。

    reference_day 是回执核对日（晚于当班快照），只用于判断哪些回执已到；
    名单始终取自当班那次回放，不会因为新数据而重排。
    """
    if type(reference_day) is not int or reference_day < audit.as_of:
        raise ValueError("回执核对日不能早于当班快照日")
    # 核对日的时点档案：只用于读取回执可见性，不参与任何排车决策。
    ledger = stage(packet, reference_day)
    labels = known_labels(ledger, reference_day)
    updated = {}
    for arm, result in audit.arms.items():
        closed, pending = [], []
        for case_id in result.roster:
            outcome = labels.get(case_id)
            if outcome is None:
                pending.append(case_id)
            else:
                closed.append(outcome)
        updated[arm] = Benefit(
            arm=arm,
            scheduled=len(result.roster),
            closed=len(closed),
            pending_receipt=len(pending),
            realized=round(fsum(item.value for item in closed), 6),
            realized_occurred=round(
                fsum(item.value for item in closed if item.occurred), 6
            ),
            pending_case_ids=tuple(pending),
        )
    return updated


def audit_payload(audit: ReplayAudit):
    """交班用的可序列化证据：名单、差额、结案与待回执分项都在其中。"""
    new_arm = audit.arms[NEW_ESTIMATOR]
    old_arm = audit.arms[OLD_ESTIMATOR]
    new_set = set(new_arm.action_line_roster)
    old_set = set(old_arm.action_line_roster)
    status_counter = {
        arm: Counter(row.status for row in result.allocation.decisions)
        for arm, result in audit.arms.items()
    }
    return {
        "project": "桥面伸缩缝复测送检",
        "as_of": audit.as_of,
        "capacity": audit.capacity,
        "action_score_line_mm": ACTION_SCORE_LINE,
        "estimators": {
            arm: {
                "roster": list(audit.arms[arm].roster),
                "above_line_roster": list(audit.arms[arm].action_line_roster),
                "used": audit.arms[arm].allocation.used,
                "states": dict(status_counter[arm]),
                "digest": audit.arms[arm].digest,
            }
            for arm in ARM_NAMES
        },
        "difference": {
            "new_only_above_line": sorted(new_set - old_set),
            "old_only_above_line": sorted(old_set - new_set),
            "shared_above_line": sorted(new_set & old_set),
            "net_extra_action_cases": audit.net_extra_action,
            "shared_count": audit.roster_overlap,
        },
        "benefits": [
            {
                **benefit.__dict__,
                "pending_case_ids": list(benefit.pending_case_ids),
            }
            for benefit in audit.benefits.values()
        ],
        "pending_difference_case_ids": list(audit.pending_difference_case_ids),
        "comparisons": [row.__dict__ for row in audit.comparisons],
        "audit_id": audit.digest,
    }
