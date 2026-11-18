"""A session with InstructionTuningTask is created and trained like any other.

The task declares its own roles (instruction, context, response), so these
tests go through the same API the session wizard uses and check that every
piece a run needs answers for it: the holdout strategy and splitter, the BLEU
and chrF metrics, and ModelJob handing the model the instruction and the
context as inputs and the response as output.

The model is a stand-in that echoes the instruction back, so no language model
is downloaded and nothing needs a GPU.

Lives under ``tests/back/api`` to reuse the ``client`` fixture from this
package's ``conftest.py``.
"""

import json
from pathlib import Path

import joblib
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from DashAI.back.core.enums.status import RunStatus
from DashAI.back.dependencies.database.models import Dataset, Metric, Run
from DashAI.back.job.base_job import JobError
from DashAI.back.job.dataset_job import DatasetJob
from DashAI.back.job.model_job import ModelJob
from DashAI.back.models.supervised_model import SupervisedModel

HOLDOUT = {
    "splitter_name": "HoldoutSplitter",
    "splitType": "random",
    "train": 0.6,
    "test": 0.2,
    "validation": 0.2,
    "shuffle": True,
    "stratify": False,
    "seed": 42,
}
METRICS = ["Bleu", "Chrf"]
TRAINED_WITH: dict = {}
#: One entry per model the run built, so a test can tell it never got there.
BUILT: list = []


class EchoInstructionModel(SupervisedModel):
    """Answers every row with its own instruction, and records what it was given."""

    COMPATIBLE_COMPONENTS = ["InstructionTuningTask"]

    def __init__(self, **kwargs):
        BUILT.append(self)

    def train(self, x_train, y_train, x_validation=None, y_validation=None):
        TRAINED_WITH["inputs"] = list(x_train.column_names)
        TRAINED_WITH["outputs"] = list(y_train.column_names)
        TRAINED_WITH["validation_rows"] = (
            None if x_validation is None else len(x_validation)
        )
        return self

    def predict(self, x):
        return list(x[x.column_names[0]])

    def save(self, filename):
        joblib.dump({}, filename)

    @classmethod
    def load(cls, filename):
        return cls()


@pytest.fixture(scope="module", name="echo_model")
def fixture_echo_model(client: TestClient):
    registry = client.app.container["component_registry"]
    registry.register_component(EchoInstructionModel)
    yield EchoInstructionModel
    registry.unregister_component(EchoInstructionModel)


def _instructions_csv(directory: Path, empty_responses: int = 0) -> Path:
    """Twenty rows; the first ``empty_responses`` have an empty response cell."""
    path = directory / "instructions.csv"
    pd.DataFrame(
        {
            "instruction": [f"Repeat the number {i}." for i in range(20)],
            "input": [f"The number is {i}." for i in range(20)],
            "output": [
                None if i < empty_responses else f"Repeat the number {i}."
                for i in range(20)
            ],
        }
    ).to_csv(path, index=False)
    return path


@pytest.fixture(scope="module", name="dataset_id")
def fixture_dataset_id(client: TestClient, tmp_path_factory) -> int:
    path = _instructions_csv(tmp_path_factory.mktemp("instructions"))
    return _load_dataset(client, path, "instruction-tuning-session")


@pytest.fixture(scope="module", name="dataset_with_empty_responses_id")
def fixture_dataset_with_empty_responses_id(
    client: TestClient, tmp_path_factory
) -> int:
    path = _instructions_csv(
        tmp_path_factory.mktemp("empty-responses"), empty_responses=2
    )
    return _load_dataset(client, path, "instruction-tuning-empty-responses")


def _load_dataset(client: TestClient, path: Path, name: str) -> int:
    session_factory = client.app.container["session_factory"]
    with session_factory() as db:
        entry = Dataset(name=name, file_path="")
        db.add(entry)
        db.commit()
        db.refresh(entry)
        DatasetJob(
            job_type="DatasetJob",
            kwargs={
                "dataset_id": entry.id,
                "url": "",
                "params": {
                    "name": name,
                    "dataloader": "CSVDataLoader",
                    "separator": ",",
                    "inferred_types": {
                        column: {"type": "Text", "dtype": "string"}
                        for column in ("instruction", "input", "output")
                    },
                },
                "file_path": path,
            },
            db=db,
        ).run()
        return entry.id


def _offered(client: TestClient, component_type: str) -> set:
    response = client.get(
        "/api/v1/component/",
        params={
            "select_types": [component_type],
            "related_component": "InstructionTuningTask",
        },
    )
    assert response.status_code == 200, response.text
    return {component["name"] for component in response.json()}


def _raw(*columns):
    return [{"kind": "raw", "name": column} for column in columns]


def _create_session(client: TestClient, dataset_id: int, name: str, roles: dict):
    return client.post(
        "/api/v1/model-session/",
        json={
            "dataset_id": dataset_id,
            "task_name": "InstructionTuningTask",
            "name": name,
            "column_roles": roles,
            "train_metrics": [],
            "validation_metrics": METRICS,
            "test_metrics": METRICS,
            "evaluation_strategy": "HoldoutEvaluationStrategy",
            "splits": json.dumps(HOLDOUT),
            "preprocessing": [],
        },
    )


def test_the_task_is_offered_holdout_only(client: TestClient):
    """Cross-validation would fine-tune the language model once per fold."""
    assert _offered(client, "EvaluationStrategy") == {"HoldoutEvaluationStrategy"}
    assert "HoldoutSplitter" in _offered(client, "Splitter")


def test_the_task_is_offered_bleu_and_chrf(client: TestClient):
    assert set(METRICS) <= _offered(client, "Metric")


def test_a_session_with_instruction_context_and_response_is_created(
    client: TestClient, dataset_id: int
):
    response = _create_session(
        client,
        dataset_id,
        "instruction-tuning-with-context",
        {
            "instruction": _raw("instruction"),
            "context": _raw("input"),
            "response": _raw("output"),
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["task_name"] == "InstructionTuningTask"


def test_a_session_without_context_is_created(client: TestClient, dataset_id: int):
    response = _create_session(
        client,
        dataset_id,
        "instruction-tuning-without-context",
        {"instruction": _raw("instruction"), "response": _raw("output")},
    )

    assert response.status_code == 201, response.text


def _create_run(client: TestClient, session_id: int) -> int:
    response = client.post(
        "/api/v1/run/",
        json={
            "model_session_id": session_id,
            "model_name": "EchoInstructionModel",
            "name": "echo run",
            "parameters": {},
            "optimizer_name": "",
            "optimizer_parameters": {},
            "plot_history_path": "",
            "plot_slice_path": "",
            "plot_contour_path": "",
            "plot_importance_path": "",
            "goal_metric": "",
            "description": "",
            "nested": None,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_a_run_hands_the_model_the_prompt_columns_and_scores_it(
    client: TestClient, dataset_id: int, echo_model
):
    session = _create_session(
        client,
        dataset_id,
        "instruction-tuning-run",
        {
            "instruction": _raw("instruction"),
            "context": _raw("input"),
            "response": _raw("output"),
        },
    )
    assert session.status_code == 201, session.text
    run_id = _create_run(client, session.json()["id"])

    TRAINED_WITH.clear()
    ModelJob(run_id=run_id).run()

    session_factory = client.app.container["session_factory"]
    with session_factory() as db:
        assert db.get(Run, run_id).status == RunStatus.FINISHED
        scores = {
            (row.split.value, row.name): row.value
            for row in db.query(Metric).filter(Metric.run_id == run_id)
        }

    # The instruction first, then the context: the order the task promises.
    assert TRAINED_WITH == {
        "inputs": ["instruction", "input"],
        "outputs": ["output"],
        "validation_rows": 4,
    }
    # The echo is the exact response, so both metrics are perfect (1.0).
    assert scores == {
        (split, metric): pytest.approx(1.0)
        for split in ("validation", "test")
        for metric in METRICS
    }


def test_a_run_with_empty_responses_fails_before_the_model_is_built(
    client: TestClient, dataset_with_empty_responses_id: int, echo_model
):
    session = _create_session(
        client,
        dataset_with_empty_responses_id,
        "instruction-tuning-empty-responses",
        {
            "instruction": _raw("instruction"),
            "context": _raw("input"),
            "response": _raw("output"),
        },
    )
    assert session.status_code == 201, session.text
    run_id = _create_run(client, session.json()["id"])

    BUILT.clear()
    # The job queue shows the user this message, so it carries the count.
    with pytest.raises(JobError, match=r"2 rows have no response \(column 'output'\)"):
        ModelJob(run_id=run_id).run()

    assert BUILT == []
    session_factory = client.app.container["session_factory"]
    with session_factory() as db:
        assert db.get(Run, run_id).status == RunStatus.ERROR
