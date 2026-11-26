from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from statistics import mean

from ..bench_recount import service as dispatch_service
from ..bench_recount.constraints import WorkOrder, apply_bench_recount, station_for
from ..bench_recount.contracts import Job, Policy
from ..hardware_medoids import service as model_service
from ..hardware_medoids.contracts import Prediction
from ..kit_evaluation import service as calibration_service
from ..kit_vectors import service as feature_service
from ..packing_plans.contracts import MeasureIssue
from ..packing_plans.service import load_samples, read_assay
from ..retail_mix import service as monitor_service
from ..scan_cutoffs.contracts import WindowRule
from .contracts import OutcomeMatch, ReplayReport, ShiftJob, ShiftLedger

MIN_TRAINING = 16
REOPEN_STATES = ('候补',)
RAW_FIELDS = ('scan_count', 'expected', 'mass_g', 'variant', 'partial', 'scan_repeat')


@dataclass(frozen=True, slots=True)
class _ShiftFit:
    assessments: tuple
    attention: frozenset
    label: str


def _mature(records, span, as_of):
    """Closed-window history on file at shift open: arrived and settled before both the shift and the window edge."""
    return tuple(sorted(
        (row for row in records
         if span.begin <= row.day < span.end
         and row.received <= as_of and row.received < span.end
         and row.observed and row.outcome is not None
         and row.result_day is not None and row.result_day <= as_of and row.result_day < span.end),
        key=lambda row: row.key))


def _outcome_index(documents):
    """Every settled outcome in the batch, keyed by the box revision it was measured on."""
    index = defaultdict(list)
    for raw in documents:
        try:
            row = read_assay(raw)
        except (MeasureIssue, ValueError, TypeError):
            continue
        if row.observed and row.outcome is not None and row.result_day is not None:
            index[(row.key, row.revision)].append(row)
    return index


def _known_outcomes(index, as_of):
    """Outcomes already on file at shift open; these release the recount bench for later shifts."""
    return {(key, revision) for (key, revision), rows in index.items()
            if any(row.received <= as_of and row.result_day <= as_of for row in rows)}


def _values(row):
    return tuple(0. if getattr(row, name) is None else float(getattr(row, name)) for name in RAW_FIELDS)


def _open_tickets(records, dispatched, decided, span, as_of):
    """Boxes on hand at shift open: arrived, still inside the replay span, no decision closed them out.

    Deliberately independent of whether an outcome has landed: dispatch is reproducible from the opening snapshot
    alone, so a backfilled late result can never pull a box into or out of a shift's list.
    """
    live = []
    for row in records:
        if not span.begin <= row.day < span.end:
            continue
        if row.received > as_of:
            continue
        if row.key in dispatched:
            continue
        if decided.get(row.key, '候补') not in REOPEN_STATES:
            continue
        live.append(row)
    return tuple(sorted(live, key=lambda row: (row.day, row.key)))


def _checkpoint_without_model(rows):
    """Fallback when the opening snapshot has too little history: hard pause rules still fire, the rest go manual."""
    empty = calibration_service.prepare_verification(())
    points = []
    for row in rows:
        prediction = Prediction(key=row.key, cohort=row.cohort, day=row.day, score=0., contributions=(),
                                missing=tuple(name for name in RAW_FIELDS if getattr(row, name) is None),
                                excursions=(), outcome=row.outcome, observed=row.observed, input_values=_values(row))
        points.append(calibration_service.check_point(prediction, empty))
    return tuple(points)


def _history_model(training, calibration, cache):
    """Feature fill, clusters and calibration are frozen across the replay: reuse by the exact history content."""
    signature = (tuple(row.signature() for row in training), tuple(row.signature() for row in calibration))
    if signature in cache:
        return cache[signature]
    if len(training) < MIN_TRAINING:
        cache[signature] = None
        return None
    state = feature_service.fit_features(training)
    train_vectors = feature_service.transform_all(training, state)
    kernel = model_service.fit_model(train_vectors, state.fingerprint)
    calibration_points = model_service.predict(
        kernel, feature_service.transform_all(calibration, state), state.fingerprint)
    verification = calibration_service.prepare_verification(calibration_points)
    baseline = monitor_service.fit_baseline(train_vectors, state.fingerprint)
    cache[signature] = (state, kernel, verification, baseline)
    return cache[signature]


def _fit_shift(candidates, training, calibration, cache):
    """Score only on what had arrived by shift open; never borrow an outcome from the shift being replayed."""
    frozen = _history_model(training, calibration, cache)
    if frozen is None:
        return _ShiftFit(_checkpoint_without_model(candidates), frozenset(), '历史不足转人工')
    state, kernel, verification, baseline = frozen
    live_vectors = feature_service.transform_all(candidates, state)
    scored = model_service.predict(kernel, live_vectors, state.fingerprint)
    checked = calibration_service.validate_predictions(scored, verification)
    drift = monitor_service.scan_current(baseline, live_vectors, state.fingerprint)
    # Missing normal or abnormal calibration outcomes leave every check uncertain; recommend sends them to manual
    # while the hard pause rule still wins. Keep the method as the shift's calibration evidence.
    return _ShiftFit(checked, frozenset(drift.domain), verification.method)


def _allocate(assessments, attention, policy, carried_units, carried_groups, station_load):
    work = [WorkOrder(dispatch_service.recommend(assessment, attention, policy), assessment)
            for assessment in assessments]
    if len({order.job.key for order in work}) != len(work):
        raise ValueError('待处理单据编号重复')
    candidates = sorted((order for order in work if order.job.state == '候选'),
                        key=lambda order: (not bool(order.job.rule_hits),
                                           -dispatch_service.dispatch_pressure(order.assessment.raw.input_values,
                                                                               order.job.estimate),
                                           -order.job.priority, order.job.cost, order.job.key))
    # 待核 boxes carried from earlier shifts still hold capacity and their group quota.
    remaining = max(0, policy.capacity - carried_units)
    used = defaultdict(int, carried_groups)
    allocated = {}

    def wait(order, reason, evidence):
        allocated[order.job.key] = order.job.change('候补', reason, evidence)

    def admit(order):
        nonlocal remaining
        job = order.job
        if job.cost > remaining:
            wait(order, 'CAPACITY_REACHED', '剩余作业额度不足')
        elif used[job.cohort] + job.cost > policy.group_quota:
            wait(order, 'GROUP_CAP_REACHED', '已达分区额度上限')
        else:
            remaining -= job.cost
            used[job.cohort] += job.cost
            allocated[job.key] = job.change('已分派', job.reason, job.summary)
            return True
        return False

    apply_bench_recount(candidates, admit, wait, initial_load=station_load)
    if set(allocated) != {order.job.key for order in candidates}:
        raise ArithmeticError('存在未经过工位规则的候选单据')
    resolved = sorted((allocated.get(order.job.key, order.job) for order in work),
                      key=lambda job: (job.state != '已分派', job.state == '观察', -job.priority, job.key))
    return tuple(resolved)


def replay_shifts(documents, capacity=12, mode='balanced', *, rule=None):
    schedule = rule or WindowRule.standard()
    start, end = schedule.replay.begin, schedule.replay.end
    policy = Policy.select(capacity, mode)
    index = _outcome_index(documents)
    dispatched: dict[str, ShiftJob] = {}
    decided: dict[str, str] = {}
    resolved_seen: set[str] = set()
    shifts: list[ShiftLedger] = []
    cache: dict = {}

    for day in range(start, end):
        records = load_samples(documents, day).entries
        # Frozen training and calibration spans keep their edges; only history on file at open counts.
        training = _mature(records, schedule.train, day)
        calibration = _mature(records, schedule.calibration, day)
        known = _known_outcomes(index, day)

        pending = [entry for key, entry in dispatched.items() if (key, entry.revision) not in known]
        resolved_now = {key for key in dispatched if (key, dispatched[key].revision) in known}
        verified = tuple(sorted(resolved_now - resolved_seen))
        resolved_seen |= resolved_now
        # 待核箱照计占用: every box dispatched in an earlier shift of this window keeps its bench slot, so a
        # backfilled late outcome can change the reconciliation but never the dispatch or the occupancy.
        carried_units = sum(entry.job.cost for entry in dispatched.values())
        station_load = Counter(entry.station for entry in dispatched.values())
        carried_groups = defaultdict(int)
        for entry in dispatched.values():
            carried_groups[entry.job.cohort] += entry.job.cost
        candidates = _open_tickets(records, dispatched, decided, schedule.replay, day)

        label = '无候选'
        jobs: tuple[Job, ...] = ()
        if candidates:
            fitted = _fit_shift(candidates, training, calibration, cache)
            label = fitted.label
            jobs = _allocate(fitted.assessments, fitted.attention, policy,
                             carried_units, carried_groups, station_load)

        by_key = {row.key: row for row in candidates}
        shift_jobs = tuple(ShiftJob(job, by_key[job.key].revision,
                                    station_for(job.cohort, _values(by_key[job.key]))) for job in jobs)
        used = sum(entry.job.cost for entry in shift_jobs if entry.job.state == '已分派')
        available = max(0, capacity - carried_units)
        for entry in shift_jobs:
            decided[entry.job.key] = entry.job.state
            if entry.job.state == '已分派':
                dispatched[entry.job.key] = entry
        shifts.append(ShiftLedger(day=day, capacity=capacity, carried=carried_units, available=available,
                                  used=used, balance=available - used, status='OPEN_RUN',
                                  calibration=label, training=len(training), candidates=len(candidates),
                                  jobs=shift_jobs, verified=verified,
                                  pending=tuple(sorted(entry.job.key for entry in pending))))

    frozen = tuple(shifts)
    matches = reconcile(documents, frozen, index=index)
    return ReplayReport(capacity, mode, start, end, frozen, matches, _stamp(frozen))


def _stamp(shifts):
    path = tuple((shift.day,
                  tuple((entry.job.key, entry.revision, entry.station, entry.job.state, entry.job.cost)
                        for entry in shift.jobs),
                  shift.carried, shift.used, shift.balance) for shift in shifts)
    return sha256(repr(('shift_replay', path)).encode()).hexdigest()[:16]


def reconcile(documents, shifts, *, index=None):
    """Match each dispatch to the outcome on the very revision that was dispatched."""
    index = index if index is not None else _outcome_index(documents)
    revisions = defaultdict(set)
    for key, revision in index:
        revisions[key].add(revision)
    matches = []
    for shift in shifts:
        for entry in shift.jobs:
            if entry.job.state != '已分派':
                continue
            key, revision = entry.job.key, entry.revision
            base = (key, revision, shift.day, entry.job.cost, entry.job.estimate)
            rows = index.get((key, revision), ())
            if not rows:
                status = 'VERSION_MISMATCH' if revisions.get(key) else 'PENDING'
                matches.append(OutcomeMatch(*base, status, None, None, None, False))
                continue
            if len({row.outcome for row in rows}) > 1:
                matches.append(OutcomeMatch(*base, 'VERSION_CONFLICT', None, None, None, False))
                continue
            settled = max(rows, key=lambda row: (row.result_day, row.received))
            late = max(settled.result_day, settled.received) > shift.day
            matches.append(OutcomeMatch(*base, 'MATCHED', settled.outcome, settled.result_day,
                                        settled.received, late))
    return tuple(matches)


def _matched(report):
    return [row for row in report.matches if row.status == 'MATCHED' and row.outcome is not None]


def outcome_metrics(report):
    counted = _matched(report)
    positive = sum(row.outcome == 1 for row in counted)
    errors = [abs(row.estimate - row.outcome) for row in counted]
    return {
        '派单箱数': len(report.matches),
        '派单工位': sum(row.cost for row in report.matches),
        '已对账': len(counted),
        '待核': sum(row.status == 'PENDING' for row in report.matches),
        '版次不符': sum(row.status == 'VERSION_MISMATCH' for row in report.matches),
        '版次冲突': sum(row.status == 'VERSION_CONFLICT' for row in report.matches),
        '晚到实绩': sum(row.late for row in counted),
        '实绩异常': positive,
        '复核命中率': round(positive / len(counted), 4) if counted else None,
        '平均绝对残差': round(mean(errors), 4) if errors else None,
    }


def export_rows(report):
    """Per-shift dispatch rows and per-box reconciled outcomes, both keyed to the opening snapshot."""
    per_shift = defaultdict(list)
    for row in report.matches:
        per_shift[row.shift_day].append(row)
    shifts = []
    dispatches = []
    for shift in report.shifts:
        states = Counter(entry.job.state for entry in shift.jobs)
        matched = [row for row in per_shift[shift.day] if row.status == 'MATCHED']
        shifts.append({'班次': shift.day, '额度': shift.capacity, '待核占用': shift.carried,
                       '可用工位': shift.available, '总占用': shift.carried + shift.used,
                       '本班派单': shift.used, '结余': shift.balance, '超限待核': shift.overrun,
                       '待核箱': len(shift.pending), '本班核销': len(shift.verified),
                       '校准': shift.calibration, '训练单': shift.training, '在办箱': shift.candidates,
                       '已分派': states.get('已分派', 0), '候补': states.get('候补', 0),
                       '暂停': states.get('暂停', 0), '转人工': states.get('人工判读', 0),
                       '观察': states.get('观察', 0),
                       '已对账': len(matched), '晚到实绩': sum(row.late for row in matched),
                       '实绩异常': sum(row.outcome == 1 for row in matched),
                       '待核未结': sum(row.status == 'PENDING' for row in per_shift[shift.day])})
        for entry in shift.jobs:
            job = entry.job
            dispatches.append({'班次': shift.day, '单号': job.key, '作业区': job.cohort,
                               '版次': entry.revision, '工位': entry.station, '处置': job.state,
                               '原因码': job.reason, '用量': job.cost, '估计': job.estimate,
                               '下界': job.lower, '上界': job.upper,
                               '命中规则': '、'.join(job.rule_hits) or '—', '处理依据': job.summary})
    outcomes = [{'班次': row.shift_day, '单号': row.key, '版次': row.revision, '用量': row.cost,
                 '估计': row.estimate, '对账状态': row.status, '实绩': row.outcome,
                 '实绩日': row.result_day, '到达日': row.received, '晚到': row.late,
                 '计入': row.status == 'MATCHED'} for row in report.matches]
    return {'stamp': report.stamp, 'start': report.start, 'end': report.end,
            'capacity': report.capacity, 'mode': report.mode,
            'metrics': outcome_metrics(report), 'shifts': shifts,
            'dispatches': dispatches, 'outcomes': outcomes}


def shift_evidence(export):
    rows = [{'核对项': '回放起始', '数量': export['start']},
            {'核对项': '回放结束', '数量': export['end']},
            {'核对项': '本班额度', '数量': export['capacity']}]
    rows.extend({'核对项': key, '数量': value} for key, value in export['metrics'].items())
    return rows
