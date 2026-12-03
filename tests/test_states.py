import pytest

from orch.states import TERMINAL, Event as E, InvalidTransition, State as S, next_state

HAPPY = [
    (S.BRAINSTORMING, E.PLAN_WRITTEN, S.AWAITING_PLAN_APPROVAL),
    (S.AWAITING_PLAN_APPROVAL, E.PLAN_APPROVED, S.BRANCH_CREATED),
    (S.BRANCH_CREATED, E.BRANCH_READY, S.IMPLEMENTING),
    (S.IMPLEMENTING, E.IMPLEMENTED, S.DRAFT_PR_CREATED),
    (S.DRAFT_PR_CREATED, E.PR_OPENED, S.REVIEWING),
    (S.REVIEWING, E.REVIEW_FAILED, S.REPAIRING),
    (S.REPAIRING, E.REPAIRED, S.REVIEWING),
    (S.REVIEWING, E.REVIEW_PASSED, S.VALIDATING),
    (S.VALIDATING, E.TESTS_PASSED, S.AWAITING_MERGE_APPROVAL),
    (S.VALIDATING, E.TESTS_FAILED, S.REPAIRING),
    (S.AWAITING_MERGE_APPROVAL, E.MERGED, S.COMPLETE),
]


@pytest.mark.parametrize("state,event,expected", HAPPY)
def test_happy_path(state, event, expected):
    assert next_state(state, event) == expected


@pytest.mark.parametrize("state", [s for s in S if s not in TERMINAL])
def test_failed_from_any_live_state_needs_human(state):
    assert next_state(state, E.FAILED) == S.NEEDS_HUMAN_ATTENTION


def test_cannot_skip_review():
    with pytest.raises(InvalidTransition):
        next_state(S.IMPLEMENTING, E.REVIEW_PASSED)


@pytest.mark.parametrize("state", sorted(TERMINAL))
def test_terminal_states_accept_nothing_but_replan(state):
    for e in E:
        if e in (E.REPLAN, E.CANCEL) and state is S.NEEDS_HUMAN_ATTENTION:
            continue
        with pytest.raises(InvalidTransition):
            next_state(state, e)


@pytest.mark.parametrize("state", [s for s in S if s not in (S.COMPLETE, S.CANCELLED)])
def test_replan_and_cancel_from_anywhere_unfinished(state):
    assert next_state(state, E.REPLAN) == S.BRAINSTORMING
    assert next_state(state, E.CANCEL) == S.CANCELLED
