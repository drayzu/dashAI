import pandas as pd
import pytest

from DashAI.back.dataloaders.classes.dashai_dataset import (
    to_dashai_dataset,
    transform_dataset_with_schema,
)
from DashAI.back.initial_components import get_initial_components
from DashAI.back.tasks.instruction_tuning_task import (
    InstructionTuningTask,
    is_empty_text,
)


def _dataset(**columns):
    schema = {
        "instruction": {"type": "Text", "dtype": "string"},
        "input": {"type": "Text", "dtype": "string"},
        "output": {"type": "Text", "dtype": "string"},
        "score": {"type": "Float", "dtype": "float64"},
    }
    frame = pd.DataFrame(columns)
    return transform_dataset_with_schema(
        to_dashai_dataset(frame), {name: schema[name] for name in frame.columns}
    )


INSTRUCTIONS = ["Summarize the ticket.", "Translate to Spanish."]
INPUTS = ["The printer does not print.", "Good morning."]
OUTPUTS = ["Printer failure.", "Buenos días."]


def test_the_task_is_registered():
    assert InstructionTuningTask in get_initial_components()


def test_the_task_declares_an_instruction_a_context_and_a_response():
    roles = {role.name: role for role in InstructionTuningTask.column_roles()}

    assert list(roles) == ["instruction", "context", "response"]
    assert roles["instruction"].required
    assert not roles["context"].required
    assert roles["response"].required


def test_each_role_suggests_the_names_of_dolly_and_alpaca_first():
    # Dolly brings instruction, context and response; Alpaca brings
    # instruction, input and output. The wizard reads these to assign them.
    roles = {
        role["name"]: role["suggested_names"]
        for role in InstructionTuningTask.get_metadata()["column_roles"]
    }

    assert roles["instruction"][0] == "instruction"
    assert roles["context"][:2] == ["context", "input"]
    assert roles["response"][:2] == ["response", "output"]


def test_no_column_name_is_suggested_for_two_roles():
    names = [
        name
        for role in InstructionTuningTask.column_roles()
        for name in role.suggested_names
    ]

    assert len(names) == len(set(names))


def test_no_role_is_transformed_by_the_preprocessing():
    metadata = InstructionTuningTask.get_metadata()

    assert metadata["takes_preprocessing"] is False


def test_the_instruction_and_the_context_feed_the_inputs():
    io = InstructionTuningTask().io_columns(
        {"instruction": ["instruction"], "context": ["input"], "response": ["output"]}
    )

    assert io.inputs == ["instruction", "input"]
    assert io.outputs == ["output"]


@pytest.mark.parametrize(
    ("inputs", "roles"),
    [
        (
            ["instruction", "input"],
            {"instruction": ["instruction"], "context": ["input"]},
        ),
        (["instruction"], {"instruction": ["instruction"], "context": []}),
    ],
)
def test_the_roles_come_back_from_the_inputs(inputs, roles):
    assert InstructionTuningTask().roles_from_io(inputs, ["output"]) == {
        **roles,
        "response": ["output"],
    }


def test_an_alpaca_dataset_is_accepted():
    dataset = _dataset(instruction=INSTRUCTIONS, input=INPUTS, output=OUTPUTS)

    prepared = InstructionTuningTask().prepare_for_task(
        dataset, ["instruction", "input"], ["output"]
    )

    assert len(prepared) == 2


def test_the_context_is_optional():
    dataset = _dataset(instruction=INSTRUCTIONS, output=OUTPUTS)

    prepared = InstructionTuningTask().prepare_for_task(
        dataset, ["instruction"], ["output"]
    )

    assert len(prepared) == 2


def test_a_response_that_is_not_text_is_rejected():
    dataset = _dataset(instruction=INSTRUCTIONS, score=[1.0, 2.0])

    with pytest.raises(TypeError):
        InstructionTuningTask().prepare_for_task(dataset, ["instruction"], ["score"])


def test_a_dataset_without_a_response_is_rejected():
    dataset = _dataset(instruction=INSTRUCTIONS, input=INPUTS)

    with pytest.raises(ValueError, match="Output cardinality"):
        InstructionTuningTask().prepare_for_task(dataset, ["instruction", "input"], [])


# --------------------------------------------------------------------------- #
# Rows the model cannot learn from
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", [None, float("nan"), "", "   ", "\n\t"])
def test_a_cell_without_text_is_empty(value):
    assert is_empty_text(value)


@pytest.mark.parametrize("value", ["Paris.", " 0 ", "nan"])
def test_a_cell_with_text_is_not(value):
    assert not is_empty_text(value)


def test_rows_without_a_response_are_counted_and_refused():
    dataset = _dataset(
        instruction=INSTRUCTIONS + ["Say hi."],
        output=["Printer failure.", None, "  "],
    )

    with pytest.raises(
        ValueError, match=r"^2 rows have no response \(column 'output'\)"
    ):
        InstructionTuningTask().prepare_for_task(dataset, ["instruction"], ["output"])


def test_the_message_names_both_roles_when_both_are_missing():
    dataset = _dataset(
        instruction=["", "Translate to Spanish."],
        input=INPUTS,
        output=["Printer failure.", ""],
    )

    with pytest.raises(
        ValueError,
        match=r"^1 row has no instruction \(column 'instruction'\) and "
        r"1 row has no response \(column 'output'\)\.",
    ):
        InstructionTuningTask().prepare_for_task(
            dataset, ["instruction", "input"], ["output"]
        )


def test_an_empty_context_is_accepted():
    dataset = _dataset(instruction=INSTRUCTIONS, input=[None, ""], output=OUTPUTS)

    prepared = InstructionTuningTask().prepare_for_task(
        dataset, ["instruction", "input"], ["output"]
    )

    assert len(prepared) == 2
