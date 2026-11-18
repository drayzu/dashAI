"""Tests for the LoRA/QLoRA language models of InstructionTuningTask.

Nothing is downloaded and nothing needs a GPU: the base model is a two-layer
Qwen2 with random weights and the tokenizer a word-level one with a chat
template in the Qwen style, both built in a temporary folder. That is enough
to check what the real model relies on: how the prompt is built, that the
loss only sees the response, and that saving keeps the adapter alone and
loading it gives back the same answers.
"""

import json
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
    tokenize_example,
)
from DashAI.back.models.hugging_face.qwen25_lora_model import Qwen25_05BInstructLoRA

pytest.importorskip("peft")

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
# The real model
# --------------------------------------------------------------------------- #


def test_qwen_is_registered_for_instruction_tuning():
    assert Qwen25_05BInstructLoRA in get_initial_components()
    assert Qwen25_05BInstructLoRA.COMPATIBLE_COMPONENTS == ["InstructionTuningTask"]
    assert Qwen25_05BInstructLoRA.hf_repos() == [
        ("Qwen/Qwen2.5-0.5B-Instruct", "model")
    ]
