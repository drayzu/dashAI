"""Tests for the LoRA/QLoRA language models of InstructionTuningTask.

Nothing is downloaded and nothing needs a GPU: the base model is a two-layer
Qwen2 with random weights and the tokenizer a word-level one with a chat
template in the Qwen style, both built in a temporary folder. That is enough
to check what the real model relies on: how the prompt is built, that the
loss only sees the response, and that saving keeps the adapter alone and
loading it gives back the same answers.
"""

import json
import logging
from pathlib import Path

import pandas as pd
import pytest
import torch

from DashAI.back.dataloaders.classes.dashai_dataset import to_dashai_dataset
from DashAI.back.initial_components import get_initial_components
from DashAI.back.models.hugging_face.base_lora_causal_lm import (
    IGNORE_INDEX,
    LoraCausalLMMixin,
    LoraCausalLMSchema,
    build_messages,
    build_prompt,
    downloaded_revision,
    tokenize_conversation,
    tokenize_example,
)
from DashAI.back.models.hugging_face.qwen25_lora_model import Qwen25_05BInstructLoRA
from DashAI.back.models.hugging_face.training_engines import (
    OPTIMIZER_ADAMW_8BIT,
    QUANT_8BIT,
    SCHEDULER_CONSTANT,
    SCHEDULER_COSINE,
    TARGET_ALL_LINEAR,
    TARGET_ATTENTION,
    TARGET_MLP,
    TrainingProgress,
    TransformersEngine,
)

pytest.importorskip("peft")

#: The linear layers of a Qwen2 block.
ATTENTION_LAYERS = {"q_proj", "k_proj", "v_proj", "o_proj"}
MLP_LAYERS = {"gate_proj", "up_proj", "down_proj"}

CHAT_TEMPLATE = (
    "{% for m in messages %}<|im_start|>{{ m['role'] }}\n"
    "{{ m['content'] }}<|im_end|>\n{% endfor %}"
    "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
)
SPECIAL = ["<unk>", "<pad>", "<|im_start|>", "<|im_end|>"]
CORPUS = [
    "system user assistant you are a helpful assistant",
    "what is the capital of france paris",
    "what is the capital of chile santiago",
    "what colour is the sky blue what is your name answer briefly",
]


def _tokenizer():
    """A byte-level BPE tokenizer like Qwen's, trained on a few sentences.

    Byte-level, like the real one, because next to a qwen2 ``config.json``
    ``AutoTokenizer`` loads it back with Qwen's own tokenizer class.
    """
    from tokenizers import Tokenizer, decoders, models, pre_tokenizers, trainers
    from transformers import PreTrainedTokenizerFast

    backend = Tokenizer(models.BPE(unk_token="<unk>"))
    backend.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    backend.decoder = decoders.ByteLevel()
    backend.train_from_iterator(
        CORPUS,
        trainers.BpeTrainer(
            vocab_size=300,
            special_tokens=SPECIAL,
            initial_alphabet=pre_tokenizers.ByteLevel.alphabet(),
        ),
    )
    tokenizer = PreTrainedTokenizerFast(
        tokenizer_object=backend,
        unk_token="<unk>",
        pad_token="<pad>",
        eos_token="<|im_end|>",
        additional_special_tokens=["<|im_start|>"],
    )
    tokenizer.chat_template = CHAT_TEMPLATE
    return tokenizer


class TinyLoraModel(LoraCausalLMMixin):
    """The shared LoRA code on a tiny random model kept in a test folder."""

    MODEL_NAME = "dashai-tests/tiny-chat"
    SCHEMA = LoraCausalLMSchema
    FOLDER: Path = None

    @classmethod
    def component_dir(cls) -> Path:
        return cls.FOLDER


@pytest.fixture(scope="module", autouse=True)
def tiny_base(tmp_path_factory):
    """Write the tiny base model where the download would have left it."""
    from transformers import Qwen2Config, Qwen2ForCausalLM

    TinyLoraModel.FOLDER = tmp_path_factory.mktemp("components") / "TinyLoraModel"
    target = TinyLoraModel._repo_dir(TinyLoraModel.MODEL_NAME)
    tokenizer = _tokenizer()
    torch.manual_seed(0)
    model = Qwen2ForCausalLM(
        Qwen2Config(
            vocab_size=len(tokenizer),
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=2,
            num_attention_heads=4,
            num_key_value_heads=2,
            max_position_embeddings=256,
            pad_token_id=tokenizer.pad_token_id,
            eos_token_id=tokenizer.eos_token_id,
        )
    )
    model.save_pretrained(target)
    tokenizer.save_pretrained(target)
    return target


def _params(**overrides):
    params = {
        name: field.json_schema_extra["placeholder"]
        for name, field in LoraCausalLMSchema.model_fields.items()
    }
    params.update(device="CPU", max_new_tokens=5, batch_size=2)
    params.update(overrides)
    return params


ROWS = pd.DataFrame(
    {
        "instruction": [
            "what is the capital of france",
            "what is the capital of chile",
            "what colour is the sky",
            "what is your name",
        ],
        "context": ["answer briefly", "", "", "answer briefly"],
        "response": ["paris", "santiago", "blue", "assistant"],
    }
)


def _x(columns=("instruction", "context")):
    return to_dashai_dataset(ROWS[list(columns)])


def _y():
    return to_dashai_dataset(ROWS[["response"]])


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def test_the_context_follows_the_instruction_in_the_user_message():
    assert build_messages("Summarize.", "Long text.", "Be brief.") == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Summarize.\n\nLong text."},
    ]


@pytest.mark.parametrize("context", [None, "", "   ", float("nan")])
def test_an_empty_context_adds_nothing(context):
    assert build_messages("Summarize.", context, "Be brief.")[1] == {
        "role": "user",
        "content": "Summarize.",
    }


def test_an_empty_system_prompt_leaves_the_template_default():
    assert build_messages("Summarize.", None, "") == [
        {"role": "user", "content": "Summarize."}
    ]


def test_the_prompt_ends_where_the_answer_starts():
    prompt = build_prompt(_tokenizer(), build_messages("hello", None, "be helpful"))

    assert prompt == (
        "<|im_start|>system\nbe helpful<|im_end|>\n"
        "<|im_start|>user\nhello<|im_end|>\n"
        "<|im_start|>assistant\n"
    )


def test_the_model_reads_the_instruction_and_the_context_of_each_row(tiny_base):
    model = TinyLoraModel(**_params(system_prompt="you are a helpful assistant"))

    prompts = model.prompts(_x())

    assert "what is the capital of france\n\nanswer briefly" in prompts[0]
    assert "what is the capital of chile<|im_end|>" in prompts[1]


def test_a_session_without_context_is_read_too(tiny_base):
    model = TinyLoraModel(**_params())

    prompts = model.prompts(_x(columns=("instruction",)))

    assert len(prompts) == len(ROWS)


# --------------------------------------------------------------------------- #
# The loss only sees the response
# --------------------------------------------------------------------------- #


def test_the_prompt_tokens_are_masked_and_the_response_ones_kept():
    tokenizer = _tokenizer()
    prompt = build_prompt(tokenizer, build_messages("what is the capital", None, ""))
    prompt_ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
    response_ids = tokenizer("paris<|im_end|>", add_special_tokens=False)["input_ids"]

    example = tokenize_example(tokenizer, prompt, "paris", max_length=100)

    assert example["input_ids"] == prompt_ids + response_ids
    assert example["labels"] == [IGNORE_INDEX] * len(prompt_ids) + response_ids
    assert example["attention_mask"] == [1] * len(example["input_ids"])


def test_the_response_ends_with_the_end_of_turn_token():
    tokenizer = _tokenizer()

    example = tokenize_example(tokenizer, "<|im_start|>assistant\n", "paris", 100)

    assert example["labels"][-1] == tokenizer.eos_token_id


def test_a_long_example_is_cut_to_max_length():
    tokenizer = _tokenizer()
    prompt = build_prompt(tokenizer, build_messages("what is the capital", None, ""))
    n_prompt = len(tokenizer(prompt, add_special_tokens=False)["input_ids"])

    example = tokenize_example(tokenizer, prompt, "paris " * 20, n_prompt + 3)

    assert len(example["input_ids"]) == n_prompt + 3
    assert sum(label != IGNORE_INDEX for label in example["labels"]) == 3


def test_an_example_whose_prompt_fills_max_length_is_left_out():
    tokenizer = _tokenizer()
    prompt = build_prompt(tokenizer, build_messages("what is the capital", None, ""))

    assert tokenize_example(tokenizer, prompt, "paris", max_length=3) is None


# --------------------------------------------------------------------------- #
# Conversations of several turns
# --------------------------------------------------------------------------- #

TURNS = [
    ("what is the capital of france", "paris"),
    ("what is the capital of chile", "santiago"),
    ("what colour is the sky", "blue"),
]


def _conversation(n_turns):
    messages = [{"role": "system", "content": "you are a helpful assistant"}]
    for question, answer in TURNS[:n_turns]:
        messages.append({"role": "user", "content": question})
        messages.append({"role": "assistant", "content": answer})
    return messages


def _learned_spans(labels):
    """The runs of labels that are learned, each one a list of token ids."""
    spans, current = [], []
    for label in labels:
        if label == IGNORE_INDEX:
            if current:
                spans.append(current)
            current = []
        else:
            current.append(label)
    return spans + [current] if current else spans


def test_a_conversation_of_one_turn_is_the_example_of_a_row():
    tokenizer = _tokenizer()
    messages = _conversation(1)
    prompt = build_prompt(tokenizer, messages[:-1])

    assert tokenize_conversation(tokenizer, messages, 100) == tokenize_example(
        tokenizer, prompt, "paris", 100
    )


@pytest.mark.parametrize("n_turns", [2, 3])
def test_every_answer_is_learned_and_nothing_else(n_turns):
    tokenizer = _tokenizer()

    example = tokenize_conversation(tokenizer, _conversation(n_turns), 500)

    learned = [tokenizer.decode(span) for span in _learned_spans(example["labels"])]
    assert learned == [f"{answer}<|im_end|>" for _, answer in TURNS[:n_turns]]


@pytest.mark.parametrize("n_turns", [2, 3])
def test_the_model_reads_the_conversation_as_the_template_writes_it(n_turns):
    tokenizer = _tokenizer()
    messages = _conversation(n_turns)

    example = tokenize_conversation(tokenizer, messages, 500)

    # The template closes the last answer with a line break the model does
    # not need to read: generation stops at the end-of-turn token.
    written = tokenizer.apply_chat_template(messages, tokenize=False)
    assert tokenizer.decode(example["input_ids"]) + "\n" == written


def test_a_template_that_rewrites_earlier_answers_is_refused():
    tokenizer = _tokenizer()
    # Hides every answer but the last, as some templates do with reasoning.
    tokenizer.chat_template = (
        "{% for m in messages %}<|im_start|>{{ m['role'] }}\n"
        "{% if m['role'] == 'assistant' and not loop.last %}...{% else %}"
        "{{ m['content'] }}{% endif %}<|im_end|>\n{% endfor %}"
        "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
    )

    with pytest.raises(ValueError, match="rewrites earlier turns"):
        tokenize_conversation(tokenizer, _conversation(2), 500)


def test_a_conversation_without_answers_is_refused():
    with pytest.raises(ValueError, match="at least one assistant message"):
        tokenize_conversation(_tokenizer(), _conversation(1)[:-1], 500)


def test_the_trainer_never_sees_a_prompt_label(tiny_base):
    model = TinyLoraModel(**_params())

    examples = model.tokenize_data(_x(), _y())

    for example, response in zip(examples, ROWS["response"], strict=True):
        learned = [label for label in example["labels"] if label != IGNORE_INDEX]
        assert model.tokenizer.decode(learned) == f"{response}<|im_end|>"


def _prompt_lengths(model):
    return [
        len(model.tokenizer(prompt, add_special_tokens=False)["input_ids"])
        for prompt in model.prompts(_x())
    ]


def test_the_rows_max_length_leaves_out_or_cuts_are_counted(tiny_base):
    # One token of room after the shortest prompt: that row keeps a single
    # token of its response, and any prompt as long as max_length is dropped.
    lengths = _prompt_lengths(TinyLoraModel(**_params()))
    max_length = min(lengths) + 1
    left_out = sum(length >= max_length for length in lengths)
    assert 0 < left_out < len(ROWS)
    model = TinyLoraModel(**_params(max_length=max_length))

    counts = model.count_examples(len(ROWS), model.tokenize_data(_x(), _y()))

    assert counts == {
        "examples": len(ROWS) - left_out,
        "examples_left_out": left_out,
        "examples_cut": len(ROWS) - left_out,
    }


def test_whole_examples_are_neither_left_out_nor_cut(tiny_base):
    model = TinyLoraModel(**_params())

    counts = model.count_examples(len(ROWS), model.tokenize_data(_x(), _y()))

    assert counts == {
        "examples": len(ROWS),
        "examples_left_out": 0,
        "examples_cut": 0,
    }


def test_training_with_no_row_that_fits_says_why(tiny_base):
    # Even the shortest prompt fills max_length: no response token is left.
    shortest = min(_prompt_lengths(TinyLoraModel(**_params())))
    model = TinyLoraModel(**_params(num_train_epochs=1, max_length=shortest))

    with pytest.raises(ValueError, match="None of the 4 training rows fits"):
        model.train(_x(), _y())


def test_an_empty_training_partition_says_so(tiny_base):
    model = TinyLoraModel(**_params())

    with pytest.raises(ValueError, match="has no rows to learn from"):
        model.count_examples(0, [])


# --------------------------------------------------------------------------- #
# Training, saving and loading
# --------------------------------------------------------------------------- #


def _lora_b_norm(model) -> float:
    return sum(
        float(p.abs().sum()) for n, p in model.model.named_parameters() if "lora_B" in n
    )


def test_only_the_adapter_is_trainable(tiny_base):
    model = TinyLoraModel(**_params())

    trainable = [n for n, p in model.model.named_parameters() if p.requires_grad]

    assert trainable
    assert all("lora_" in name for name in trainable)


def test_training_moves_the_adapter_and_records_the_loss(tiny_base):
    # 5 epochs of 2 batches: 10 updates, and the loss is logged every 5.
    model = TinyLoraModel(
        **_params(num_train_epochs=5, gradient_accumulation_steps=1, learning_rate=1e-2)
    )
    assert _lora_b_norm(model) == 0.0

    model.train(_x(), _y())

    assert _lora_b_norm(model) > 0.0
    assert model.training_summary["epochs"] == 5
    assert model.training_summary["examples"] == len(ROWS)
    assert model.training_summary["examples_left_out"] == 0
    assert model.training_summary["examples_cut"] == 0
    assert model.training_summary["loss"]


def test_zero_epochs_leaves_the_base_model_answering(tiny_base):
    """A new adapter's second matrix is zero, so it changes nothing yet."""
    from transformers import AutoModelForCausalLM

    model = TinyLoraModel(**_params(num_train_epochs=0)).train(_x(), _y())
    base = AutoModelForCausalLM.from_pretrained(tiny_base)
    batch = model.tokenizer(model.prompts(_x())[:1], return_tensors="pt")

    with torch.no_grad():
        adapted = model.model(**batch).logits
        original = base(**batch).logits

    assert model.training_summary == {"epochs": 0}
    assert torch.allclose(adapted, original)


def test_predict_returns_one_text_per_row(tiny_base):
    model = TinyLoraModel(**_params(num_train_epochs=0)).train(_x(), _y())

    answers = model.predict(_x())

    assert len(answers) == len(ROWS)
    assert all(isinstance(answer, str) for answer in answers)


def test_predict_answers_every_row_when_the_last_batch_is_short(tiny_base):
    model = TinyLoraModel(**_params(num_train_epochs=0, generation_batch_size=3))

    answers = model.train(_x(), _y()).predict(_x())

    assert len(answers) == len(ROWS)


def test_predict_before_training_is_refused(tiny_base):
    from sklearn.exceptions import NotFittedError

    with pytest.raises(NotFittedError):
        TinyLoraModel(**_params()).predict(_x())


def test_save_keeps_the_adapter_and_not_the_base_model(tiny_base, tmp_path):
    model = TinyLoraModel(**_params(num_train_epochs=1)).train(_x(), _y())

    model.save(tmp_path / "run")

    saved = {path.name for path in (tmp_path / "run").iterdir()}
    assert {"adapter_config.json", "adapter_model.safetensors"} <= saved
    assert "model.safetensors" not in saved
    info = json.loads((tmp_path / "run" / TinyLoraModel.INFO_FILE).read_text())
    assert info["base_model"] == TinyLoraModel.MODEL_NAME
    assert info["params"]["num_train_epochs"] == 1
    assert info["fitted"] is True


def test_a_loaded_adapter_gives_the_same_answers(tiny_base, tmp_path):
    model = TinyLoraModel(
        **_params(num_train_epochs=2, gradient_accumulation_steps=1, learning_rate=1e-2)
    ).train(_x(), _y())
    model.save(tmp_path / "run")

    loaded = TinyLoraModel.load(tmp_path / "run")

    assert loaded.fitted
    assert loaded.training_summary == model.training_summary
    assert loaded.predict(_x()) == model.predict(_x())


def test_an_adapter_of_another_base_model_is_refused(tiny_base, tmp_path):
    model = TinyLoraModel(**_params(num_train_epochs=0)).train(_x(), _y())
    model.save(tmp_path / "run")
    info_file = tmp_path / "run" / TinyLoraModel.INFO_FILE
    info = json.loads(info_file.read_text())
    info["base_model"] = "someone/else"
    info_file.write_text(json.dumps(info))

    with pytest.raises(ValueError, match="trained on someone/else"):
        TinyLoraModel.load(tmp_path / "run")


def test_qlora_on_cpu_is_refused(tiny_base):
    with pytest.raises(ValueError, match="needs an NVIDIA GPU"):
        TinyLoraModel(**_params(method="QLoRA", device="CPU"))


# --------------------------------------------------------------------------- #
# Seed and base model revision
# --------------------------------------------------------------------------- #


def _adapter(model, matrix):
    return [
        parameter.detach().clone()
        for name, parameter in model.model.named_parameters()
        if matrix in name
    ]


def _same(first, second) -> bool:
    return all(torch.equal(a, b) for a, b in zip(first, second, strict=True))


def test_the_seed_sets_the_adapters_starting_values(tiny_base):
    first = _adapter(TinyLoraModel(**_params(seed=7)), "lora_A")
    again = _adapter(TinyLoraModel(**_params(seed=7)), "lora_A")
    other = _adapter(TinyLoraModel(**_params(seed=8)), "lora_A")

    assert _same(first, again)
    assert not _same(first, other)


def test_the_same_seed_trains_the_same_adapter(tiny_base):
    def trained(seed):
        model = TinyLoraModel(
            **_params(
                seed=seed,
                num_train_epochs=2,
                gradient_accumulation_steps=1,
                learning_rate=1e-2,
            )
        )
        return _adapter(model.train(_x(), _y()), "lora_B")

    assert _same(trained(3), trained(3))


#: The model's logger: caplog has to raise its level, which the app keeps
#: above WARNING.
LOGGER = "DashAI.back.models.hugging_face.base_lora_causal_lm"


def _write_download_metadata(folder: Path, commits: dict) -> None:
    """Leave what snapshot_download leaves: one metadata file per file."""
    metadata = folder / ".cache" / "huggingface" / "download"
    metadata.mkdir(parents=True, exist_ok=True)
    for name, commit in commits.items():
        (metadata / f"{name}.metadata").write_text(
            f"{commit}\nsome-etag\n1794369138.26\n", encoding="utf-8"
        )


def test_the_revision_is_read_from_the_download_metadata(tmp_path):
    _write_download_metadata(
        tmp_path, {"config.json": "7ae5576", "model.safetensors": "7ae5576"}
    )

    assert downloaded_revision(tmp_path) == "7ae5576"


def test_a_folder_downloaded_again_in_part_shows_both_revisions(tmp_path):
    _write_download_metadata(
        tmp_path, {"config.json": "bbb2", "model.safetensors": "aaa1"}
    )

    assert downloaded_revision(tmp_path) == "aaa1,bbb2"


def test_a_folder_without_metadata_has_no_revision(tmp_path):
    assert downloaded_revision(tmp_path) is None
    assert downloaded_revision(tmp_path / "missing") is None


@pytest.fixture(name="revision")
def fixture_revision(monkeypatch):
    """Set the revision the download folder holds, as the test needs it."""

    def set_revision(value):
        monkeypatch.setattr(
            TinyLoraModel, "_downloaded_base_revision", lambda self: value
        )

    return set_revision


def _saved_run(folder: Path) -> Path:
    TinyLoraModel(**_params(num_train_epochs=0)).train(_x(), _y()).save(folder)
    return folder


def test_a_run_records_its_seed_and_the_revision_it_was_trained_on(
    tiny_base, tmp_path, revision
):
    revision("rev-1")

    run = _saved_run(tmp_path / "run")

    info = json.loads((run / TinyLoraModel.INFO_FILE).read_text())
    assert info["base_model_revision"] == "rev-1"
    assert info["params"]["seed"] == 42


def test_loading_on_another_revision_warns(tiny_base, tmp_path, revision, caplog):
    revision("rev-1")
    run = _saved_run(tmp_path / "run")
    revision("rev-2")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        loaded = TinyLoraModel.load(run)

    assert "trained on revision rev-1" in caplog.text
    assert "the downloaded one is revision rev-2" in caplog.text
    assert loaded.base_model_revision == "rev-1"


def test_loading_on_the_same_revision_says_nothing(
    tiny_base, tmp_path, revision, caplog
):
    revision("rev-1")
    run = _saved_run(tmp_path / "run")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        TinyLoraModel.load(run)

    assert "revision" not in caplog.text


def test_a_run_saved_without_seed_or_revision_still_loads(
    tiny_base, tmp_path, revision, caplog
):
    """As the runs trained before both were recorded."""
    revision("rev-2")
    run = _saved_run(tmp_path / "run")
    info_file = run / TinyLoraModel.INFO_FILE
    info = json.loads(info_file.read_text())
    del info["base_model_revision"]
    del info["params"]["seed"]
    info_file.write_text(json.dumps(info))

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        loaded = TinyLoraModel.load(run)

    assert loaded.base_model_revision is None
    assert loaded.seed == 42
    assert "revision" not in caplog.text


# --------------------------------------------------------------------------- #
# The Transformers engine reports its progress
# --------------------------------------------------------------------------- #


class Recorder(TrainingProgress):
    """Writes down what the engine reports; stops when told to."""

    def __init__(self, stop=False):
        self.steps, self.epochs, self.stop, self.asked = [], [], stop, 0

    def on_step(self, step, loss):
        self.steps.append(step)

    def on_epoch(self, epoch):
        self.epochs.append(epoch)

    def should_stop(self):
        self.asked += 1
        return self.stop


def _train_with(recorder, tmp_path, epochs):
    model = TinyLoraModel(**_params(gradient_accumulation_steps=1))
    params = {**model.params, "num_train_epochs": epochs}
    return model.engine.train(
        model.tokenize_data(_x(), _y()), params, tmp_path, recorder
    )


def test_the_engine_reports_every_epoch_once_and_the_logged_losses(tmp_path):
    # 5 epochs of 2 batches: 10 updates, and the Trainer logs every 5.
    recorder = Recorder()

    summary = _train_with(recorder, tmp_path, epochs=5)

    assert recorder.epochs == [1, 2, 3, 4, 5]
    assert recorder.steps == [5, 10]
    assert [entry["step"] for entry in summary["loss"]] == [5, 10]


def test_the_engine_stops_after_the_update_in_which_it_was_asked(tmp_path):
    recorder = Recorder(stop=True)

    _train_with(recorder, tmp_path, epochs=5)

    # Asked once, after the first update, and nothing else was trained.
    assert recorder.asked == 1
    assert recorder.epochs == []


# --------------------------------------------------------------------------- #
# Every hyperparameter reaches the library
# --------------------------------------------------------------------------- #

#: (hyperparameter, value, argument of TrainingArguments, what it must hold).
TRAINER_ARGUMENTS = [
    ("num_train_epochs", 3, "num_train_epochs", 3),
    ("max_steps", 7, "max_steps", 7),
    ("batch_size", 4, "per_device_train_batch_size", 4),
    ("gradient_accumulation_steps", 2, "gradient_accumulation_steps", 2),
    ("learning_rate", 1e-3, "learning_rate", 1e-3),
    ("lr_scheduler", SCHEDULER_COSINE, "lr_scheduler_type", "cosine"),
    # The Trainer's plain "constant" would ignore the warmup.
    ("lr_scheduler", SCHEDULER_CONSTANT, "lr_scheduler_type", "constant_with_warmup"),
    ("warmup_steps", 3, "warmup_steps", 3),
    ("weight_decay", 0.01, "weight_decay", 0.01),
    ("optimizer", OPTIMIZER_ADAMW_8BIT, "optim", "adamw_bnb_8bit"),
    ("gradient_checkpointing", True, "gradient_checkpointing", True),
    ("seed", 7, "seed", 7),
]
#: (hyperparameter, value, attribute of LoraConfig, what it must hold).
ADAPTER_ARGUMENTS = [
    ("lora_r", 16, "r", 16),
    ("lora_alpha", 32, "lora_alpha", 32),
    ("lora_dropout", 0.1, "lora_dropout", 0.1),
    ("target_modules", TARGET_ATTENTION, "target_modules", ATTENTION_LAYERS),
    ("target_modules", TARGET_MLP, "target_modules", MLP_LAYERS),
]
#: Read by the model class or when loading, and tested elsewhere in this file.
NOT_A_LIBRARY_ARGUMENT = {
    "method",
    "quantization",
    "device",
    "max_length",
    "system_prompt",
    "max_new_tokens",
    "generation_batch_size",
    "log_validation_every_n_epochs",
}


def test_every_hyperparameter_is_checked():
    """A new hyperparameter has to be added above, or it may reach nothing."""
    checked = {name for name, *_ in TRAINER_ARGUMENTS + ADAPTER_ARGUMENTS}

    assert checked | NOT_A_LIBRARY_ARGUMENT == set(LoraCausalLMSchema.model_fields)


@pytest.mark.parametrize(("name", "value", "argument", "expected"), TRAINER_ARGUMENTS)
def test_the_hyperparameter_reaches_the_trainer(
    tmp_path, name, value, argument, expected
):
    args = TransformersEngine()._training_arguments(
        _params(**{name: value}), str(tmp_path)
    )

    assert getattr(args, argument) == expected


@pytest.mark.parametrize(("name", "value", "attribute", "expected"), ADAPTER_ARGUMENTS)
def test_the_hyperparameter_reaches_the_adapter(name, value, attribute, expected):
    config = TransformersEngine()._lora_config(_params(**{name: value}))

    assert getattr(config, attribute) == expected


def test_the_defaults_train_as_the_trainer_did_before_they_existed(tmp_path):
    """Before, these arguments were not passed: the Trainer used its own."""
    from transformers import TrainingArguments

    args = TransformersEngine()._training_arguments(_params(), str(tmp_path))
    trainer_default = TrainingArguments(output_dir=str(tmp_path))

    for argument in (
        "max_steps",
        "lr_scheduler_type",
        "warmup_steps",
        "weight_decay",
        "optim",
        "gradient_checkpointing",
    ):
        assert getattr(args, argument) == getattr(trainer_default, argument), argument


def test_the_default_adapter_and_quantization_are_the_ones_used_before():
    engine = TransformersEngine()

    assert engine._lora_config(_params()).target_modules == "all-linear"
    quantization = engine._quantization_config(_params())
    assert quantization.load_in_4bit
    assert quantization.bnb_4bit_quant_type == "nf4"
    assert quantization.bnb_4bit_use_double_quant


def test_8_bit_quantization_reaches_bitsandbytes():
    quantization = TransformersEngine()._quantization_config(
        _params(quantization=QUANT_8BIT)
    )

    assert quantization.load_in_8bit
    assert not quantization.load_in_4bit


def test_the_quantization_only_applies_to_qlora():
    (rule,) = LoraCausalLMSchema.rules

    assert rule.field == "quantization"
    assert rule.effect == "disable"


def _adapted_layers(model) -> set:
    return {
        name.split(".")[-1]
        for name, module in model.model.named_modules()
        if hasattr(module, "lora_A")
    }


@pytest.mark.parametrize(
    ("choice", "layers"),
    [
        (TARGET_ALL_LINEAR, ATTENTION_LAYERS | MLP_LAYERS),
        (TARGET_ATTENTION, ATTENTION_LAYERS),
        (TARGET_MLP, MLP_LAYERS),
    ],
)
def test_the_adapter_goes_on_the_chosen_layers(tiny_base, choice, layers):
    model = TinyLoraModel(**_params(target_modules=choice))

    assert _adapted_layers(model) == layers


def test_max_steps_wins_over_the_epochs(tiny_base):
    # 5 epochs of 2 batches would be 10 updates.
    def steps(max_steps):
        model = TinyLoraModel(
            **_params(
                num_train_epochs=5, gradient_accumulation_steps=1, max_steps=max_steps
            )
        )
        return model.train(_x(), _y()).training_summary["steps"]

    assert steps(0) == 10
    assert steps(3) == 3


def test_gradient_checkpointing_saves_memory_not_results(tiny_base):
    """It recomputes what it did not keep, with the same dropout."""

    def trained(checkpointing):
        model = TinyLoraModel(
            **_params(
                num_train_epochs=2,
                gradient_accumulation_steps=1,
                learning_rate=1e-2,
                gradient_checkpointing=checkpointing,
            )
        )
        model.train(_x(), _y())
        assert model.model.base_model.model.is_gradient_checkpointing == checkpointing
        return _adapter(model, "lora_B")

    for plain, checkpointed in zip(trained(False), trained(True), strict=True):
        assert torch.allclose(plain, checkpointed, atol=1e-6)


def test_the_8_bit_optimizer_on_cpu_is_refused(tiny_base):
    model = TinyLoraModel(**_params(optimizer=OPTIMIZER_ADAMW_8BIT))

    with pytest.raises(ValueError, match="needs an NVIDIA GPU"):
        model.train(_x(), _y())


def test_a_run_saved_before_these_hyperparameters_still_loads(tiny_base, tmp_path):
    run = _saved_run(tmp_path / "run")
    info_file = run / TinyLoraModel.INFO_FILE
    info = json.loads(info_file.read_text())
    new = {
        "quantization",
        "target_modules",
        "max_steps",
        "lr_scheduler",
        "warmup_steps",
        "weight_decay",
        "optimizer",
        "gradient_checkpointing",
    }
    info["params"] = {k: v for k, v in info["params"].items() if k not in new}
    info_file.write_text(json.dumps(info))

    loaded = TinyLoraModel.load(run)

    assert {name: loaded.params[name] for name in new} == {
        name: _params()[name] for name in new
    }


# --------------------------------------------------------------------------- #
# The real model
# --------------------------------------------------------------------------- #


def test_qwen_is_registered_for_instruction_tuning():
    assert Qwen25_05BInstructLoRA in get_initial_components()
    assert Qwen25_05BInstructLoRA.COMPATIBLE_COMPONENTS == ["InstructionTuningTask"]
    assert Qwen25_05BInstructLoRA.hf_repos() == [
        ("Qwen/Qwen2.5-0.5B-Instruct", "model")
    ]
