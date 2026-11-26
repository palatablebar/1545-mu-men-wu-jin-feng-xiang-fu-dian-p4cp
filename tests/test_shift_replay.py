from copy import deepcopy

from hingepack.packing_plans.service import load_samples
from hingepack.pipeline import open_fixture, preview
from hingepack.scan_cutoffs.contracts import WindowRule
from hingepack.shift_replay.contracts import ReplayReport
from hingepack.shift_replay.service import (_mature, export_rows, outcome_metrics, reconcile,
                                            replay_shifts)

SPANS = WindowRule.standard()


def records():
    return deepcopy(open_fixture()['records'])


def shifted(documents, key, **changes):
    return [{**raw, **changes} if raw['key'] == key else raw for raw in deepcopy(documents)]


def blank_outcomes(documents, keys=None, days=None):
    updated = []
    for raw in deepcopy(documents):
        if (keys is None or raw['key'] in keys) and (days is None or days(raw)):
            raw = {**raw, 'result_day': None, 'outcome': None}
        updated.append(raw)
    return updated


def paths(report):
    return [(shift.day, shift.carried, shift.used, shift.balance,
             tuple((entry.job.key, entry.revision, entry.station, entry.job.state, entry.job.cost)
                   for entry in shift.jobs)) for shift in report.shifts]


def dispatched_keys(report):
    return {entry.job.key for shift in report.shifts for entry in shift.jobs if entry.job.state == '已分派'}


def dispatched_day(report, key):
    return next(shift.day for shift in report.shifts for entry in shift.jobs
                if entry.job.key == key and entry.job.state == '已分派')


def test_each_shift_only_sees_history_on_file_at_open():
    cutoff = 65
    records_at_open = load_samples(records(), cutoff).entries
    training = _mature(records_at_open, SPANS.train, cutoff)
    calibration = _mature(records_at_open, SPANS.calibration, cutoff)
    assert training and calibration
    assert all(row.received <= cutoff and row.result_day <= cutoff for row in training + calibration)
    # A settlement that lands after the shift opens must not be picked up by the opening snapshot.
    late = shifted(records(), 'BX-1222', received=66, result_day=70)
    reopened = _mature(load_samples(late, cutoff).entries, SPANS.calibration, cutoff)
    assert len(reopened) == len(calibration)


def test_live_outcomes_never_leak_into_the_dispatch_shift():
    dataset = records()
    stripped = shifted(dataset, 'BX-1221', result_day=None, outcome=None)
    with_outcome = replay_shifts(dataset)
    without = replay_shifts(stripped)
    day = dispatched_day(with_outcome, 'BX-1221')
    assert day == 66
    first = next(shift for shift in with_outcome.shifts if shift.day == day)
    second = next(shift for shift in without.shifts if shift.day == day)
    assert [(e.job.key, e.job.state, e.job.cost) for e in first.jobs] == \
           [(e.job.key, e.job.state, e.job.cost) for e in second.jobs]


def test_pause_rule_survives_missing_calibration_but_rest_go_manual():
    blanked = blank_outcomes(records(), days=lambda raw: 43 <= raw['day'] < 62)
    report = replay_shifts(blanked)
    assert any(shift.calibration == 'sparse-risk' for shift in report.shifts)
    states = {entry.job.key: entry.job for shift in report.shifts for entry in shift.jobs}
    paused = [job for job in states.values() if job.state == '暂停']
    assert paused and all(job.reason == 'REPEAT_SCAN' for job in paused)
    assert all(job.state in {'暂停', '人工判读'} for job in states.values())
    manual = [job for job in states.values() if job.state == '人工判读']
    assert manual and all(job.reason == 'INSUFFICIENT_CALIBRATION' for job in manual)
    assert outcome_metrics(report)['派单箱数'] == 0


def test_single_class_calibration_also_routes_manual():
    blanked = blank_outcomes(records(), days=lambda raw: 43 <= raw['day'] < 62 and raw['outcome'] == 0)
    report = replay_shifts(blanked)
    states = {entry.job.key: entry.job for shift in report.shifts for entry in shift.jobs}
    assert states and all(job.state in {'暂停', '人工判读'} for job in states.values())
    assert all(job.reason == 'INSUFFICIENT_CALIBRATION'
               for job in states.values() if job.state == '人工判读')


def test_late_backfill_is_reconciled_without_moving_the_dispatch():
    dataset = records()
    base = replay_shifts(dataset)
    keys = dispatched_keys(base)
    assert keys
    muted = blank_outcomes(dataset, keys=keys, days=lambda raw: raw['day'] >= 65)
    muted_report = replay_shifts(muted)
    assert paths(base) == paths(muted_report)
    assert outcome_metrics(muted_report)['待核'] == len(keys)
    # Backfill the same outcomes, only several days later than they originally landed.
    settled = {raw['key']: raw for raw in dataset if raw['key'] in keys and raw['day'] >= 65}
    late = []
    for raw in deepcopy(muted):
        source = settled.get(raw['key'])
        if source:
            raw['result_day'] = source['result_day'] + 8
            raw['outcome'] = source['outcome']
        late.append(raw)
    late_report = replay_shifts(late)
    assert paths(base) == paths(late_report)
    metrics = outcome_metrics(late_report)
    assert metrics['已对账'] == len(keys)
    assert metrics['待核'] == 0
    assert metrics['晚到实绩'] == len(keys)


def test_pending_boxes_still_hold_bench_capacity():
    dataset = records()
    base = replay_shifts(dataset)
    keys = dispatched_keys(base)
    muted = blank_outcomes(dataset, keys=keys, days=lambda raw: raw['day'] >= 65)
    report = replay_shifts(muted)
    for shift, reference in zip(report.shifts, base.shifts):
        assert shift.carried == reference.carried
        assert shift.available == reference.available
        assert shift.balance == reference.balance


def test_occupancy_adds_up_on_every_shift():
    report = replay_shifts(records())
    for shift in report.shifts:
        assert shift.carried + shift.used + shift.balance == shift.capacity + shift.overrun
        assert 0 <= shift.used <= shift.available
    for row in export_rows(report)['shifts']:
        assert row['待核占用'] + row['本班派单'] + row['结余'] == row['额度'] + row['超限待核']


def test_backfill_into_a_newer_revision_is_not_counted():
    dataset = records()
    base = replay_shifts(dataset)
    entry = next(entry for shift in base.shifts for entry in shift.jobs
                 if entry.job.state == '已分派' and entry.revision == 1)
    key = entry.job.key
    day = dispatched_day(base, key)
    muted = blank_outcomes(dataset, keys={key}, days=lambda raw: raw['day'] >= 65)
    source = next(raw for raw in dataset if raw['key'] == key and raw['day'] >= 65)
    muted.append({**source, 'revision': 2, 'received': day + 1, 'result_day': day + 9, 'outcome': 1.0})
    matches = reconcile(muted, base.shifts)
    match = next(row for row in matches if row.key == key)
    assert match.revision == 1
    assert match.status == 'VERSION_MISMATCH'
    assert match.outcome is None and not match.late
    metrics = outcome_metrics(ReplayReport(base.capacity, base.mode, base.start, base.end,
                                           base.shifts, matches, base.stamp))
    assert metrics['版次不符'] == 1
    assert metrics['已对账'] == len(dispatched_keys(base)) - 1


def test_export_lists_every_shift_and_every_dispatch():
    report = replay_shifts(records())
    exported = export_rows(report)
    assert len(exported['shifts']) == SPANS.replay.end - SPANS.replay.begin
    assert len(exported['dispatches']) == sum(len(shift.jobs) for shift in report.shifts)
    assert len(exported['outcomes']) == outcome_metrics(report)['派单箱数']
    assert {row['班次'] for row in exported['shifts']} == {shift.day for shift in report.shifts}
    for row in exported['dispatches']:
        assert row['处置'] in {'已分派', '候补', '暂停', '人工判读', '观察'}
    for row in exported['outcomes']:
        assert row['计入'] == (row['对账状态'] == 'MATCHED')


def test_input_order_never_moves_the_replay():
    import random
    dataset = records()
    shuffled = list(dataset)
    random.Random(11).shuffle(shuffled)
    forward = replay_shifts(dataset)
    backward = replay_shifts(shuffled)
    assert paths(forward) == paths(backward)
    assert export_rows(forward)['metrics'] == export_rows(backward)['metrics']
    assert forward.stamp == backward.stamp


def test_capacity_changes_scope_without_touching_the_history_snapshot():
    tight = replay_shifts(records(), capacity=1)
    wide = replay_shifts(records(), capacity=60, mode='focus')
    assert {shift.training for shift in tight.shifts} == {shift.training for shift in wide.shifts}
    assert outcome_metrics(tight)['派单工位'] < outcome_metrics(wide)['派单工位']


def test_pipeline_exposes_shift_replay():
    result = preview()
    replay = result['replay']
    assert replay['start'] == SPANS.replay.begin and replay['end'] == SPANS.replay.end
    assert replay['capacity'] == result['capacity']
    assert replay['metrics']['派单箱数'] == len(replay['outcomes'])
    assert replay['dispatches'] and replay['shifts']


def test_replay_route_matches_the_ledger_payload():
    from hingepack.entry import app
    web = app.test_client()
    run = web.post('/api/hingepack/run', json={'capacity': 7, 'strategy': 'focus'}).get_json()
    found = web.get('/api/hingepack/replay?capacity=7&strategy=focus')
    assert found.status_code == 200
    assert found.get_json() == {**run['replay'], 'run_id': run['run_id']}


def test_replay_export_is_a_downloadable_document():
    from hingepack.entry import app
    response = app.test_client().get('/api/hingepack/replay/export?capacity=7')
    assert response.status_code == 200
    assert 'attachment' in response.headers['Content-Disposition']
    body = response.get_json()
    assert body['capacity'] == 7 and body['shifts'] and 'metrics' in body
