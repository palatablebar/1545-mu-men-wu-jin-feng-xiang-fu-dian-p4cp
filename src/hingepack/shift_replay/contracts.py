from dataclasses import dataclass

from ..bench_recount.contracts import Job


@dataclass(frozen=True, slots=True)
class ShiftJob:
    """One dispatch decision taken at a replay shift, pinned to the box revision that was on file."""

    job: Job
    revision: int
    station: str

    def evidence(self):
        job = self.job
        return {'key': job.key, 'zone': job.cohort, 'revision': self.revision, 'station': self.station,
                'estimate': job.estimate, 'lower': job.lower, 'upper': job.upper, 'state': job.state,
                'reason': job.reason, 'cost': job.cost, 'priority': job.priority, 'hits': list(job.rule_hits),
                'summary': job.summary}


@dataclass(frozen=True, slots=True)
class ShiftLedger:
    day: int
    capacity: int
    carried: int
    available: int
    used: int
    balance: int
    status: str
    calibration: str
    training: int
    candidates: int
    jobs: tuple[ShiftJob, ...]
    verified: tuple[str, ...]
    pending: tuple[str, ...]

    def __post_init__(self):
        if self.carried < 0 or self.available != max(0, self.capacity - self.carried):
            raise ArithmeticError('开班占用结转不平衡')
        if not 0 <= self.used <= self.available:
            raise ArithmeticError('本班派单超出口径')
        if self.balance != self.available - self.used:
            raise ArithmeticError('班次工位余额不平衡')

    @property
    def overrun(self):
        """Carried 待核 boxes beyond the whole shift capacity, reported rather than silently dropped."""
        return max(0, self.carried - self.capacity)


@dataclass(frozen=True, slots=True)
class OutcomeMatch:
    key: str
    revision: int
    shift_day: int
    cost: int
    estimate: float
    status: str
    outcome: float | None
    result_day: int | None
    received: int | None
    late: bool


@dataclass(frozen=True, slots=True)
class ReplayReport:
    capacity: int
    mode: str
    start: int
    end: int
    shifts: tuple[ShiftLedger, ...]
    matches: tuple[OutcomeMatch, ...]
    stamp: str

    def dispatched(self):
        return tuple((shift.day, entry) for shift in self.shifts for entry in shift.jobs
                     if entry.job.state == '已分派')
