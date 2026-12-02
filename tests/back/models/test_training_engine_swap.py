"""The LoRA model class works with any training engine.

The engine here is fake: no Transformers, no PEFT, no PyTorch model, and a
word tokenizer written in a few lines. If the model class still builds the
examples, trains, scores the validation rows, predicts, saves and loads a
run, then it does not depend on the library that trains it, and another
library only needs another engine.
"""

import json
from pathlib import Path

import pandas as pd
import pytest

from DashAI.back.core.enums.metrics import LevelEnum, SplitEnum
from DashAI.back.dataloaders.classes.dashai_dataset import to_dashai_dataset
from DashAI.back.models.hugging_face.base_lora_causal_lm import (
    IGNORE_INDEX,
    LoraCausalLMMixin,
    LoraCausalLMSchema,
)
from DashAI.back.models.hugging_face.training_engines import TrainingEngine

END = "<end>"


class WordTokenizer:
    """The two things the model class asks of a tokenizer, and no more."""

    eos_token = END

    def __init__(self):
        self.vocab = {END: 0}

    @property
    def eos_token_id(self):
        return self.vocab[END]

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=True):
        text = " ".join(f"<{m['role']}> {m['content']} {END}" for m in messages)
        return f"{text} <assistant>" if add_generation_prompt else text

    def __call__(self, text, add_special_tokens=False):
        words = text.replace(END, f" {END} ").split()
        return {"input_ids": [self.vocab.setdefault(w, len(self.vocab)) for w in words]}

    def decode(self, ids):
        words = {i: w for w, i in self.vocab.items()}
        return " ".join(words[i] for i in ids)


class FakeEngine(TrainingEngine):
    """Trains nothing: it remembers what it was given and answers one word."""

    def __init__(self):
        self.model = None
        self.examples = None
        self.answer = "untrained"

    def load(self, base_source, adapter_dir, params):
        self.tokenizer = WordTokenizer()
        if adapter_dir is not None:
            self.answer = (Path(adapter_dir) / "answer.txt").read_text()

    def train(self, examples, params, scratch_dir, progress):
        self.examples = examples
        for epoch in range(1, params["num_train_epochs"] + 1):
            progress.on_step(epoch, 1.0 / epoch)
            progress.on_epoch(epoch)
        self.answer = "trained"
        return {
            "peak_gpu_memory_mb": None,
            "steps": params["num_train_epochs"],
            "loss": [{"step": 1, "loss": 1.0}],
        }

    def generate(self, prompts, max_new_tokens, batch_size):
        return [self.answer] * len(prompts)

    def save_adapter(self, directory):
        (Path(directory) / "answer.txt").write_text(self.answer)


class FakeEngineModel(LoraCausalLMMixin):
    MODEL_NAME = "dashai-tests/fake"
    SCHEMA = LoraCausalLMSchema
    ENGINE = FakeEngine
    FOLDER: Path = None

    @classmethod
    def component_dir(cls) -> Path:
        return cls.FOLDER


@pytest.fixture(autouse=True)
def component_folder(tmp_path):
    FakeEngineModel.FOLDER = tmp_path / "components"


ROWS = pd.DataFrame(
    {
        "instruction": ["capital of france", "capital of chile", "colour of sky"],
        "context": ["briefly", "", ""],
        "response": ["paris", "santiago", "blue"],
    }
)


def _x():
    return to_dashai_dataset(ROWS[["instruction", "context"]])


def _y():
    return to_dashai_dataset(ROWS[["response"]])


def _model(**overrides):
    params = {"device": "CPU", "num_train_epochs": 2}
    params.update(overrides)
    return FakeEngineModel(**params)


def test_no_library_model_or_tokenizer_is_involved():
    model = _model()

    assert model.model is None
    assert isinstance(model.tokenizer, WordTokenizer)


def test_the_engine_gets_examples_whose_labels_the_model_chose():
    model = _model()

    model.train(_x(), _y())

    tokenizer = model.tokenizer
    for example, response in zip(model.engine.examples, ROWS["response"], strict=True):
        learned = [label for label in example["labels"] if label != IGNORE_INDEX]
        assert tokenizer.decode(learned) == f"{response} {END}"


def test_the_training_summary_joins_the_models_counts_and_the_engines():
    model = _model().train(_x(), _y())

    assert model.training_summary["epochs"] == 2
    assert model.training_summary["examples"] == len(ROWS)
    assert model.training_summary["loss"] == [{"step": 1, "loss": 1.0}]
    assert "seconds" in model.training_summary


def test_the_validation_is_scored_on_the_epochs_the_user_chose(monkeypatch):
    model = _model(num_train_epochs=4, log_validation_every_n_epochs=2)
    scored = []
    monkeypatch.setattr(
        model, "calculate_metrics", lambda **kwargs: scored.append(kwargs)
    )

    model.train(_x(), _y(), _x(), _y())

    assert [call["log_index"] for call in scored] == [2, 4]
    assert all(call["split"] == SplitEnum.VALIDATION for call in scored)
    assert all(call["level"] == LevelEnum.EPOCH for call in scored)


def test_predict_goes_through_the_engine():
    model = _model().train(_x(), _y())

    assert model.predict(_x()) == ["trained"] * len(ROWS)


def test_a_run_saves_and_loads_through_the_engine(tmp_path):
    model = _model().train(_x(), _y())

    model.save(tmp_path / "run")
    loaded = FakeEngineModel.load(tmp_path / "run")

    info = json.loads((tmp_path / "run" / FakeEngineModel.INFO_FILE).read_text())
    assert info["base_model"] == FakeEngineModel.MODEL_NAME
    assert loaded.fitted
    assert loaded.training_summary == model.training_summary
    assert loaded.predict(_x()) == ["trained"] * len(ROWS)
