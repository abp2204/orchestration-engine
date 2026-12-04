"""The orchestrator's state machine. Only the engine calls next_state; agents never do."""

from enum import StrEnum


class State(StrEnum):
    BRAINSTORMING = "BRAINSTORMING"
    AWAITING_PLAN_APPROVAL = "AWAITING_PLAN_APPROVAL"
    BRANCH_CREATED = "BRANCH_CREATED"
    WRITING_TESTS = "WRITING_TESTS"  # the QA agent writes acceptance tests from the approved plan
    REVIEWING_TESTS = "REVIEWING_TESTS"  # the brainstorm agent checks the tests match what was meant
    IMPLEMENTING = "IMPLEMENTING"
    DRAFT_PR_CREATED = "DRAFT_PR_CREATED"
    REVIEWING = "REVIEWING"
    REPAIRING = "REPAIRING"
    VALIDATING = "VALIDATING"
    AWAITING_MERGE_APPROVAL = "AWAITING_MERGE_APPROVAL"
    COMPLETE = "COMPLETE"
    NEEDS_HUMAN_ATTENTION = "NEEDS_HUMAN_ATTENTION"
    CANCELLED = "CANCELLED"


class Event(StrEnum):
    PLAN_WRITTEN = "PLAN_WRITTEN"
    PLAN_APPROVED = "PLAN_APPROVED"
    BRANCH_READY = "BRANCH_READY"
    WRITE_TESTS = "WRITE_TESTS"  # branch ready, and this project has a QA agent write the tests first
    TESTS_WRITTEN = "TESTS_WRITTEN"
    TESTS_APPROVED = "TESTS_APPROVED"
    TESTS_REJECTED = "TESTS_REJECTED"
    IMPLEMENTED = "IMPLEMENTED"
    PR_OPENED = "PR_OPENED"
    REVIEW_FAILED = "REVIEW_FAILED"
    REVIEW_PASSED = "REVIEW_PASSED"
    REPAIRED = "REPAIRED"
    TESTS_PASSED = "TESTS_PASSED"
    TESTS_FAILED = "TESTS_FAILED"
    MERGED = "MERGED"
    FAILED = "FAILED"
    HUMAN_RESUMED = "HUMAN_RESUMED"
    REPLAN = "REPLAN"  # human: back to brainstorming, from any state but COMPLETE
    CANCEL = "CANCEL"  # human: stop this run for good (orch cancel)
    HUMAN_STEERED = "HUMAN_STEERED"  # log-only: the human typed into an agent's pane


class InvalidTransition(Exception):
    pass


TERMINAL: frozenset[State] = frozenset({State.COMPLETE, State.NEEDS_HUMAN_ATTENTION, State.CANCELLED})
FINISHED: frozenset[State] = frozenset({State.COMPLETE, State.CANCELLED})  # a new run of the task may start

TRANSITIONS: dict[tuple[State, Event], State] = {
    (State.BRAINSTORMING, Event.PLAN_WRITTEN): State.AWAITING_PLAN_APPROVAL,
    (State.AWAITING_PLAN_APPROVAL, Event.PLAN_APPROVED): State.BRANCH_CREATED,
    (State.BRANCH_CREATED, Event.BRANCH_READY): State.IMPLEMENTING,
    (State.BRANCH_CREATED, Event.WRITE_TESTS): State.WRITING_TESTS,
    (State.WRITING_TESTS, Event.TESTS_WRITTEN): State.REVIEWING_TESTS,
    (State.REVIEWING_TESTS, Event.TESTS_REJECTED): State.WRITING_TESTS,
    (State.REVIEWING_TESTS, Event.TESTS_APPROVED): State.IMPLEMENTING,
    (State.IMPLEMENTING, Event.IMPLEMENTED): State.DRAFT_PR_CREATED,
    (State.DRAFT_PR_CREATED, Event.PR_OPENED): State.REVIEWING,
    (State.REVIEWING, Event.REVIEW_FAILED): State.REPAIRING,
    (State.REPAIRING, Event.REPAIRED): State.REVIEWING,
    (State.REVIEWING, Event.REVIEW_PASSED): State.VALIDATING,
    (State.VALIDATING, Event.TESTS_PASSED): State.AWAITING_MERGE_APPROVAL,
    (State.VALIDATING, Event.TESTS_FAILED): State.REPAIRING,
    (State.AWAITING_MERGE_APPROVAL, Event.MERGED): State.COMPLETE,
}


def next_state(state: State, event: Event) -> State:
    if event is Event.REPLAN and state not in FINISHED:
        return State.BRAINSTORMING
    if event is Event.CANCEL and state not in FINISHED:
        return State.CANCELLED
    if state in TERMINAL:
        raise InvalidTransition(f"{state} is terminal")
    if event is Event.FAILED:
        return State.NEEDS_HUMAN_ATTENTION
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise InvalidTransition(f"{event} is not valid in {state}") from None
