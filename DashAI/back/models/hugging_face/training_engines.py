"""Training engines: the library that loads, trains and runs a LoRA model.

A fine-tuned language model in DashAI has two halves. The model class
(``base_lora_causal_lm.py``) knows what DashAI needs: how a row becomes chat
messages, which tokens the model learns from, which rows were cut or left
out, the hyperparameters, the base model's revision and what a saved run
records. The engine knows how one library does the rest: load the base model
(quantized or not) with an adapter, train it on examples that are already
tokenized, generate answers and save the adapter.

Keeping the two apart means another library (Unsloth, a plain PyTorch loop)
is one more engine class, with no change to the task, the models or the
interface. Libraries were compared before choosing these operations; the
reasons are in the thesis notes (fase 12a).

Two rules every engine follows:

- It trains on the examples it is given, labels included. It never decides
  which tokens are learned: libraries do that each in their own way, and in
  DashAI it is decided once, before the engine sees the data.
- It reports progress through a ``TrainingProgress`` and nothing else, so the
  live metrics do not depend on a library's own callback system.
"""

import shutil
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, Optional

# Values of the hyperparameters with a fixed set of choices. They name the
# idea, not a library's spelling of it: each engine translates them to its
# own (Transformers calls the cosine schedule "cosine", another library may
# not).
LORA = "LoRA"
QLORA = "QLoRA"

QUANT_4BIT = "4-bit"
QUANT_8BIT = "8-bit"

TARGET_ALL_LINEAR = "All linear"
TARGET_ATTENTION = "Attention"
TARGET_MLP = "MLP"

SCHEDULER_LINEAR = "Linear"
SCHEDULER_COSINE = "Cosine"
SCHEDULER_CONSTANT = "Constant"

OPTIMIZER_ADAMW = "AdamW"
OPTIMIZER_ADAMW_8BIT = "AdamW 8-bit"


class TrainingProgress:
    """What an engine reports while it trains.

    The model class implements it; this default does nothing, so an engine
    can train without one.
    """

    def on_step(self, step: int, loss: float) -> None:
        """Called with the training loss after an optimizer update.

        An engine may call it only every few updates, as its library logs
        the loss.

        Parameters
        ----------
        step : int
            Updates done so far, from 1.
        loss : float
            The training loss at that update.
        """

    def on_epoch(self, epoch: int) -> None:
        """Called after each full pass over the training examples.

        Parameters
        ----------
        epoch : int
            Epochs done so far, from 1.
        """

    def should_stop(self) -> bool:
        """Whether the user asked to stop, keeping what was trained.

        Returns
        -------
        bool
            True to end the training after the current update.
        """
        return False


class TrainingEngine(ABC):
    """The operations DashAI needs from a training library.

    After ``load``, ``tokenizer`` is the model's tokenizer. The model class
    only asks it to apply the chat template (``apply_chat_template``) and to
    turn text into token ids (calling it), so an engine whose library has its
    own tokenizer only needs to offer those two.
    """

    tokenizer = None

    @abstractmethod
    def load(self, base_source: str, adapter_dir: Optional[str], params: Dict) -> None:
        """Load the base model and put an adapter on it.

        Parameters
        ----------
        base_source : str
            Where the base model is: the download folder or a Hub repo id.
        adapter_dir : str or None
            A run saved by ``save_adapter`` to restore. None creates a new
            adapter that, before training, leaves the base model's answers
            unchanged.
        params : dict
            The model's validated hyperparameters.

        Raises
        ------
        ValueError
            If the hyperparameters cannot run on this machine (for instance,
            QLoRA without a GPU).
        """

    @abstractmethod
    def train(
        self,
        examples: List[Dict[str, List[int]]],
        params: Dict,
        scratch_dir: Path,
        progress: TrainingProgress,
    ) -> Dict:
        """Train the adapter on examples that are already tokenized.

        Parameters
        ----------
        examples : list of dict
            ``input_ids``, ``attention_mask`` and ``labels`` per example.
            Labels of -100 are not learned.
        params : dict
            The model's validated hyperparameters.
        scratch_dir : Path
            A folder the engine may use while training. It is emptied after.
        progress : TrainingProgress
            Told about every update and epoch, and asked whether to stop.

        Returns
        -------
        dict
            ``peak_gpu_memory_mb`` (None without a GPU), ``steps`` (the
            updates done) and ``loss``, a list of ``{"step", "epoch",
            "loss"}``.

        Raises
        ------
        ValueError
            If a hyperparameter cannot run on this machine (for instance, an
            optimizer that needs a GPU).
        """

    @abstractmethod
    def generate(
        self, prompts: List[str], max_new_tokens: int, batch_size: int
    ) -> List[str]:
        """Generate one answer per prompt, greedily, without the prompt.

        Parameters
        ----------
        prompts : list of str
            Prompts already built with the chat template.
        max_new_tokens : int
            Longest answer, in tokens.
        batch_size : int
            Prompts generated together.

        Returns
        -------
        list of str
            One answer per prompt, in the same order.
        """

    @abstractmethod
    def save_adapter(self, directory: Path) -> None:
        """Save the adapter and the tokenizer, never the base model.

        Parameters
        ----------
        directory : Path
            The run's folder. It exists already.
        """


class TransformersEngine(TrainingEngine):
    """Transformers with PEFT: the ``Trainer`` and a PEFT adapter.

    Precision: bfloat16 on GPUs that compute in it natively (Ampere and
    newer) and float32 everywhere else. float16 is not used: it overflows
    easily in training and is not faster on older GPUs such as Pascal, which
    have no tensor cores.

    The hyperparameters with a fixed set of choices are translated to
    Transformers' and PEFT's names by the tables below, so the schema does
    not depend on how these libraries spell them.
    """

    #: Layers that get an adapter. The names of the attention and MLP layers
    #: are those of Llama-style models (Qwen, Llama, Mistral, Gemma); PEFT
    #: refuses a model that has none of them.
    TARGET_MODULES = {
        TARGET_ALL_LINEAR: "all-linear",
        TARGET_ATTENTION: ["q_proj", "k_proj", "v_proj", "o_proj"],
        TARGET_MLP: ["gate_proj", "up_proj", "down_proj"],
    }
    SCHEDULERS = {
        SCHEDULER_LINEAR: "linear",
        SCHEDULER_COSINE: "cosine",
        # The Trainer's plain "constant" ignores the warmup.
        SCHEDULER_CONSTANT: "constant_with_warmup",
    }
    OPTIMIZERS = {
        # The Trainer's default: what every run used before it was a choice.
        OPTIMIZER_ADAMW: "adamw_torch_fused",
        OPTIMIZER_ADAMW_8BIT: "adamw_bnb_8bit",
    }

    def __init__(self):
        self.model = None
        self.method = LORA
        self.device = "CPU"

    def _resolve_device(self, device: str) -> str:
        """Decide where the model runs.

        A GPU that was asked for but is not there falls back to the CPU, so a
        run saved on a machine with a GPU still loads on one without.

        Parameters
        ----------
        device : str
            The device the user chose, "GPU" or "CPU".

        Returns
        -------
        str
            "GPU" or "CPU".

        Raises
        ------
        ValueError
            If QLoRA would have to run on the CPU: bitsandbytes needs a GPU.
        """
        import torch

        on_gpu = device.upper() == "GPU" and torch.cuda.is_available()
        if self.method == QLORA and not on_gpu:
            raise ValueError(
                "QLoRA loads the base model quantized with bitsandbytes, which "
                "needs an NVIDIA GPU. Choose LoRA to train on CPU."
            )
        return "GPU" if on_gpu else "CPU"

    def _dtype(self):
        """Choose the precision of the base model and of the training.

        Returns
        -------
        torch.dtype
            bfloat16 where the GPU computes in it natively (Ampere and
            newer), float32 elsewhere.
        """
        import torch

        if self.device == "GPU" and torch.cuda.get_device_capability()[0] >= 8:
            return torch.bfloat16
        return torch.float32

    def _quantization_config(self, params: Dict):
        """How QLoRA stores the frozen base model.

        Parameters
        ----------
        params : dict
            The validated hyperparameters; only ``quantization`` is read.

        Returns
        -------
        transformers.BitsAndBytesConfig
            4 bits in NF4, the format the QLoRA paper introduced for weights
            that follow a normal distribution, with its scales quantized too
            (double quantization); or 8 bits.
        """
        from transformers import BitsAndBytesConfig

        if params["quantization"] == QUANT_8BIT:
            return BitsAndBytesConfig(load_in_8bit=True)
        return BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            # The 4-bit weights are unpacked to this precision to compute.
            bnb_4bit_compute_dtype=self._dtype(),
        )

    def _lora_config(self, params: Dict):
        """The adapter: its rank, scale, dropout and the layers it adapts.

        Parameters
        ----------
        params : dict
            The validated hyperparameters.

        Returns
        -------
        peft.LoraConfig
            The configuration of a new adapter.
        """
        from peft import LoraConfig

        return LoraConfig(
            r=params["lora_r"],
            lora_alpha=params["lora_alpha"],
            lora_dropout=params["lora_dropout"],
            # "all-linear" is every linear layer of the transformer blocks
            # (attention and MLP), whatever the architecture calls them. The
            # output layer is always left out.
            target_modules=self.TARGET_MODULES[params["target_modules"]],
            task_type="CAUSAL_LM",
        )

    def _training_arguments(self, params: Dict, output_dir: str):
        """The ``Trainer``'s arguments for these hyperparameters.

        Parameters
        ----------
        params : dict
            The validated hyperparameters.
        output_dir : str
            The temporary folder of this run.

        Returns
        -------
        transformers.TrainingArguments
            The arguments of the training.
        """
        import torch
        from transformers import TrainingArguments

        return TrainingArguments(
            output_dir=output_dir,
            num_train_epochs=params["num_train_epochs"],
            # 0 in the form means "train for the epochs"; the Trainer says
            # that with -1. A positive value wins over the epochs.
            max_steps=params["max_steps"] or -1,
            per_device_train_batch_size=params["batch_size"],
            gradient_accumulation_steps=params["gradient_accumulation_steps"],
            learning_rate=params["learning_rate"],
            lr_scheduler_type=self.SCHEDULERS[params["lr_scheduler"]],
            warmup_steps=params["warmup_steps"],
            weight_decay=params["weight_decay"],
            optim=self.OPTIMIZERS[params["optimizer"]],
            gradient_checkpointing=params["gradient_checkpointing"],
            # The non-reentrant variant, which PyTorch recommends: the older
            # one needs the inputs to require gradients, and with a frozen
            # base model they do not.
            gradient_checkpointing_kwargs={"use_reentrant": False},
            logging_steps=5,
            # Nothing is kept from the temporary folder: the adapter is saved
            # by DashAI when the run ends.
            save_strategy="no",
            report_to=[],
            bf16=self._dtype() == torch.bfloat16,
            use_cpu=self.device == "CPU",
            # The examples carry only the columns the model reads.
            remove_unused_columns=False,
            # The order of the examples and the dropout.
            seed=params["seed"],
        )

    def load(self, base_source: str, adapter_dir: Optional[str], params: Dict) -> None:
        """Load the tokenizer, the base model and the adapter.

        Parameters
        ----------
        base_source : str
            Where the base model is: the download folder or a Hub repo id.
        adapter_dir : str or None
            A saved run to restore, or None for a new adapter.
        params : dict
            The validated hyperparameters: the method, the quantization, the
            device, the adapter's and the seed.
        """
        from peft import PeftModel, get_peft_model
        from transformers import AutoModelForCausalLM, AutoTokenizer, set_seed

        self.method = params["method"]
        self.device = self._resolve_device(params["device"])

        # A saved run keeps its own tokenizer, so the chat template it was
        # trained with travels with it.
        self.tokenizer = AutoTokenizer.from_pretrained(adapter_dir or base_source)
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token

        load_kwargs = {"dtype": self._dtype()}
        if self.method == QLORA:
            load_kwargs["quantization_config"] = self._quantization_config(params)
            # A quantized model cannot be moved after loading: it is placed
            # on the GPU as it loads.
            load_kwargs["device_map"] = {"": 0}

        base = AutoModelForCausalLM.from_pretrained(base_source, **load_kwargs)

        if adapter_dir is not None:
            self.model = PeftModel.from_pretrained(base, adapter_dir)
            return

        if self.method == QLORA:
            from peft import prepare_model_for_kbit_training

            # Keeps the layer norms in full precision and lets gradients flow
            # through the frozen quantized layers to the adapter. Gradient
            # checkpointing, when chosen, is turned on by the Trainer.
            base = prepare_model_for_kbit_training(
                base, use_gradient_checkpointing=False
            )

        # The adapter's first matrix starts at random values. The Trainer
        # seeds itself only once it is created, after this, so without this
        # line the same hyperparameters would start from a different adapter.
        set_seed(params["seed"])
        self.model = get_peft_model(base, self._lora_config(params))

    def train(
        self,
        examples: List[Dict[str, List[int]]],
        params: Dict,
        scratch_dir: Path,
        progress: TrainingProgress,
    ) -> Dict:
        """Train with the Hugging Face ``Trainer``.

        Parameters
        ----------
        examples : list of dict
            Tokenized examples with their labels.
        params : dict
            The validated hyperparameters.
        scratch_dir : Path
            Where the ``Trainer`` writes its temporary files.
        progress : TrainingProgress
            Told about every update and epoch, and asked whether to stop.

        Returns
        -------
        dict
            ``peak_gpu_memory_mb``, ``steps`` and ``loss``.

        Raises
        ------
        ValueError
            If the 8-bit optimizer would have to run on the CPU.
        """
        import torch
        from datasets import Dataset
        from transformers import DataCollatorForSeq2Seq, Trainer

        # Checked here and not in load: a saved run only predicts, and the
        # optimizer it was trained with does not matter for that.
        if params["optimizer"] == OPTIMIZER_ADAMW_8BIT and self.device == "CPU":
            raise ValueError(
                "AdamW 8-bit comes from bitsandbytes, which needs an NVIDIA "
                "GPU. Choose AdamW to train on CPU."
            )

        scratch_dir.mkdir(parents=True, exist_ok=True)
        run_output_dir = tempfile.mkdtemp(prefix="lora_", dir=str(scratch_dir))

        # Training pads on the right; generation sets the left side itself.
        self.tokenizer.padding_side = "right"
        trainer = Trainer(
            model=self.model,
            args=self._training_arguments(params, run_output_dir),
            train_dataset=Dataset.from_list(examples),
            # Pads each batch to its longest example; the labels are padded
            # with -100, so padding never counts in the loss either.
            data_collator=DataCollatorForSeq2Seq(
                self.tokenizer, padding=True, label_pad_token_id=-100
            ),
            callbacks=[_trainer_callback(progress)],
        )

        if self.device == "GPU":
            torch.cuda.reset_peak_memory_stats()
        try:
            trainer.train()
        finally:
            shutil.rmtree(run_output_dir, ignore_errors=True)

        return {
            "peak_gpu_memory_mb": (
                round(torch.cuda.max_memory_allocated() / 2**20)
                if self.device == "GPU"
                else None
            ),
            # With max_steps, or when stopped, not epochs × batches.
            "steps": trainer.state.global_step,
            "loss": [
                {"step": entry["step"], "epoch": entry["epoch"], "loss": entry["loss"]}
                for entry in trainer.state.log_history
                if "loss" in entry
            ],
        }

    def generate(
        self, prompts: List[str], max_new_tokens: int, batch_size: int
    ) -> List[str]:
        """Generate greedily, in batches, with left padding.

        Parameters
        ----------
        prompts : list of str
            Prompts already built with the chat template.
        max_new_tokens : int
            Longest answer, in tokens.
        batch_size : int
            Prompts generated together.

        Returns
        -------
        list of str
            One answer per prompt, without the prompt.
        """
        import torch

        # A quantized model was placed on the GPU as it loaded and cannot move.
        if self.method != QLORA:
            self.model.to("cuda" if self.device == "GPU" else "cpu")
        self.model.eval()
        answers = []
        # Left padding, so every prompt in a batch ends right where the
        # generation starts. Put back afterwards: validation during training
        # calls this between two training steps, which pad on the right.
        padding_side = self.tokenizer.padding_side
        self.tokenizer.padding_side = "left"
        try:
            for start in range(0, len(prompts), batch_size):
                batch = self.tokenizer(
                    prompts[start : start + batch_size],
                    return_tensors="pt",
                    padding=True,
                    add_special_tokens=False,
                ).to(self.model.device)
                with torch.no_grad():
                    generated = self.model.generate(
                        **batch,
                        max_new_tokens=max_new_tokens,
                        do_sample=False,
                        pad_token_id=self.tokenizer.pad_token_id,
                    )
                # The output repeats the prompt: keep only what was generated.
                new_tokens = generated[:, batch["input_ids"].shape[1] :]
                answers.extend(
                    text.strip()
                    for text in self.tokenizer.batch_decode(
                        new_tokens, skip_special_tokens=True
                    )
                )
        finally:
            self.tokenizer.padding_side = padding_side
        return answers

    def save_adapter(self, directory: Path) -> None:
        """Save the adapter's weights and the tokenizer.

        Parameters
        ----------
        directory : Path
            The run's folder.
        """
        # On a PEFT model this writes only the adapter's weights.
        self.model.save_pretrained(directory)
        self.tokenizer.save_pretrained(directory)


def _trainer_callback(progress: TrainingProgress):
    """A ``Trainer`` callback that passes its events on to ``progress``.

    Built here rather than at import time because transformers is an
    optional extra of DashAI.

    Parameters
    ----------
    progress : TrainingProgress
        What the model class wants to hear about.

    Returns
    -------
    transformers.TrainerCallback
        The callback to give the ``Trainer``.
    """
    from transformers import TrainerCallback

    class ProgressCallback(TrainerCallback):
        def __init__(self):
            self.last_epoch = 0

        def on_log(self, args, state, control, logs=None, **kwargs):
            # The Trainer logs the loss every logging_steps updates.
            if logs and "loss" in logs:
                progress.on_step(state.global_step, logs["loss"])

        def on_step_end(self, args, state, control, **kwargs):
            if progress.should_stop():
                control.should_training_stop = True

        def on_epoch_end(self, args, state, control, **kwargs):
            epoch = int(state.epoch)
            # Report each epoch once, as DashAI's MetricsCallback does.
            if epoch > self.last_epoch:
                self.last_epoch = epoch
                progress.on_epoch(epoch)

    return ProgressCallback()
