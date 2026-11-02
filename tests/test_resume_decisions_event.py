import pytest
from ag_ui.core import ResumeEntry, RunAgentInput
from rb2.core.events import resume_decisions_event


def _decision(payload: object) -> dict:
    run_input = RunAgentInput(
        thread_id="t",
        run_id="r",
        messages=[],
        tools=[],
        context=[],
        state={},
        forwarded_props={},
        resume=[ResumeEntry(interrupt_id="c1", status="resolved", payload=payload)],
    )
    event = resume_decisions_event(run_input)
    assert event is not None
    (decision,) = event.value["decisions"]
    return decision


def test_an_approval_with_edits_is_recorded_as_edited_without_the_arguments():
    decision = _decision({"approved": True, "editedArgs": {"message": "secret"}})

    assert decision == {"interrupt_id": "c1", "approved": True, "edited": True}


@pytest.mark.parametrize(
    "payload",
    [{"approved": True}, {"approved": False, "editedArgs": {"message": "x"}}, {"approved": True, "editedArgs": "x"}],
)
def test_an_approval_without_usable_edits_or_a_decline_is_not_edited(payload):
    assert "edited" not in _decision(payload)
