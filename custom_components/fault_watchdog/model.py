"""Incident transitions and notification eligibility, independent of Home Assistant."""
from dataclasses import dataclass, replace
from uuid import uuid4


@dataclass(frozen=True)
class Incident:
    id: str
    opened_at: float
    attempts: int = 0
    last_attempt: float | None = None
    had_uncertain_action: bool = False
    uncertain_scope: str | None = None
    settling_scope: str | None = None
    settling_until: float = 0
    cleared_at: float | None = None
    last_notice: float | None = None
    recovery_notice_sent: bool = False


@dataclass
class Observation:
    since: float = 0
    fault: bool | None = None
    sampled: bool = False

    def update(self, value: bool | None, now: float) -> None:
        if not self.sampled or value is not self.fault:
            self.since = now
        self.fault = value
        self.sampled = True


def transition(incident, observation, now, fault_seconds, healthy_seconds):
    """Accept only confirmed evidence and require continuous observations."""
    if observation.fault is True and now - observation.since >= fault_seconds:
        if incident is None or incident.cleared_at is not None:
            return Incident(uuid4().hex, now)
    if observation.fault is False and now - observation.since >= healthy_seconds:
        if incident is not None and incident.cleared_at is None:
            return replace(incident, cleared_at=now, uncertain_scope=None)
    return incident


def notice_kind(incident, observation, now, repeat_seconds, report_recovery):
    """Only expose current observations, even when delivery was deferred."""
    if incident is None:
        return None
    if incident.cleared_at is not None:
        if (observation.fault is False and report_recovery
                and incident.last_notice is not None and not incident.recovery_notice_sent):
            return "recovered"
    elif observation.fault is True and (
        incident.last_notice is None
        or repeat_seconds is not None and now - incident.last_notice >= repeat_seconds
    ):
        return "fault"
    return None
