"""Shared base for language models fine-tuned with LoRA or QLoRA adapters.

The training follows the same steps as the Opus-MT translation models
(``base_opus_mt_transformer.py``): tokenize, train, generate in ``predict``.
What changes is that the model is a causal language model (a chat model such
as Qwen2.5-Instruct) and that only a small LoRA adapter is trained and saved,
never the base weights.

This class decides what DashAI needs and no library does for it: how a row
becomes messages, which tokens are learned, which rows were cut, what a run
records. Loading, training, generating and saving the adapter go through a
training engine (``training_engines.py``): Transformers with PEFT by default,
and another library only needs another engine.

How an example becomes training data:

1. The instruction and the optional context become a user message, the
   system prompt (a hyperparameter) a system message, and the response an
   assistant message. A conversation of several turns is the same list with
   more user and assistant messages.
2. The tokenizer's chat template turns the messages before each assistant
   message into the prompt text the model was instruction-tuned with, ending
   where that answer starts.
3. Each answer, followed by the end-of-turn token, comes after its prompt.
4. The labels copy the tokens, but everything that is not an answer is
   replaced by -100, the value PyTorch's cross-entropy ignores. So the loss
   only measures how well the model produces the answers: it is never
   trained to write prompts or the user's turns.
"""

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Union

from sklearn.exceptions import NotFittedError

from DashAI.back.core.enums.metrics import LevelEnum, SplitEnum
from DashAI.back.core.schema_fields import (
    BaseSchema,
    Eq,
    F,
    Relevance,
    bool_field,
    enum_field,
    float_field,
    int_field,
    none_type,
    schema_field,
    string_field,
)
from DashAI.back.core.utils import MultilingualString
from DashAI.back.dependencies.downloads.downloadable import HFPretrainedDownloadMixin
from DashAI.back.models.hugging_face.training_engines import (
    LORA,
    OPTIMIZER_ADAMW,
    OPTIMIZER_ADAMW_8BIT,
    QLORA,
    QUANT_4BIT,
    QUANT_8BIT,
    SCHEDULER_CONSTANT,
    SCHEDULER_COSINE,
    SCHEDULER_LINEAR,
    TARGET_ALL_LINEAR,
    TARGET_ATTENTION,
    TARGET_MLP,
    TrainingEngine,
    TrainingProgress,
    TransformersEngine,
)
from DashAI.back.models.instruction_tuning_model import InstructionTuningModel
from DashAI.back.models.utils import (
    GPU_OR_CPU,
    GPU_OR_CPU_PLACEHOLDER,
    resolve_temp_checkpoint_dir,
)

if TYPE_CHECKING:
    from DashAI.back.dataloaders.classes.dashai_dataset import DashAIDataset

logger = logging.getLogger(__name__)

#: Label value that PyTorch's cross-entropy skips: the prompt's tokens get it.
IGNORE_INDEX = -100


def build_messages(
    instruction: str, context: Optional[str] = None, system_prompt: Optional[str] = None
) -> List[Dict[str, str]]:
    """Turn one row of the dataset into chat messages.

    The context, when the row has one, goes after the instruction in the same
    user message, separated by a blank line: it is the text the instruction
    refers to. An empty system prompt adds no system message, so the chat
    template falls back to the model's own default.

    Parameters
    ----------
    instruction : str
        What is asked of the model.
    context : str, optional
        Text the instruction refers to. None, an empty string or a value that
        is not text (an empty CSV cell may arrive as a float NaN) means the
        row has no context.
    system_prompt : str, optional
        Instruction given to the model before the user message.

    Returns
    -------
    list of dict
        The chat messages, each with a ``role`` and a ``content``.
    """
    user = str(instruction).strip()
    # Only text counts: an empty cell may arrive as None or as a float NaN,
    # and str(NaN) would put the word "nan" in the prompt.
    if isinstance(context, str) and context.strip():
        user = f"{user}\n\n{context.strip()}"
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user})
    return messages


def build_prompt(tokenizer, messages: List[Dict[str, str]]) -> str:
    """Turn chat messages into the prompt text the model was tuned with.

    Parameters
    ----------
    tokenizer : transformers.PreTrainedTokenizerBase
        A tokenizer with a chat template.
    messages : list of dict
        The messages of ``build_messages``.

    Returns
    -------
    str
        The prompt, ending where the assistant's answer starts.
    """
    return tokenizer.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=True
    )


def tokenize_example(
    tokenizer, prompt: str, response: str, max_length: int
) -> Optional[Dict[str, List[int]]]:
    """Tokenize a prompt and its response, with the loss only on the response.

    The prompt and the response are tokenized separately so it is known
    exactly which tokens belong to each. The response ends with the
    end-of-turn token (``eos_token``), so the model also learns where to stop.

    Parameters
    ----------
    tokenizer : transformers.PreTrainedTokenizerBase
        The model's tokenizer.
    prompt : str
        The prompt text of ``build_prompt``.
    response : str
        The response the model should learn to give.
    max_length : int
        Maximum tokens of the example, prompt and response together.

    Returns
    -------
    dict or None
        ``input_ids``, ``attention_mask`` and ``labels``, cut to
        ``max_length`` tokens. None when the prompt alone fills
        ``max_length``: no response token would be left to learn from.
    """
    return _tokenize_pieces(
        tokenizer,
        [(prompt, False), (str(response) + tokenizer.eos_token, True)],
        max_length,
    )


def conversation_pieces(tokenizer, messages: List[Dict[str, str]]) -> List[tuple]:
    """Split a conversation into the text the model reads and the text it learns.

    Every assistant message is learned, each followed by the end-of-turn
    token. Everything else (the system prompt, the user's turns and the
    template's own markers) is only read. A conversation with a single
    assistant message gives exactly the prompt and response of
    ``tokenize_example``.

    The template renders the messages before each answer. Those texts must
    grow by appending: the prompt of the second answer has to start with the
    first prompt and the first answer. A template that rewrites earlier turns
    (for instance, one that drops the reasoning of past answers) would make
    the learned tokens differ from the text the model reads, so it is
    refused.

    Parameters
    ----------
    tokenizer : transformers.PreTrainedTokenizerBase
        A tokenizer with a chat template.
    messages : list of dict
        The conversation, each message with a ``role`` and a ``content``.

    Returns
    -------
    list of tuple
        ``(text, learned)`` pieces, in order.

    Raises
    ------
    ValueError
        If there is no assistant message, or the template rewrites earlier
        turns.
    """
    pieces = []
    read_so_far = ""
    for position, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        prompt = build_prompt(tokenizer, messages[:position])
        if not prompt.startswith(read_so_far):
            raise ValueError(
                "The model's chat template rewrites earlier turns of a "
                "conversation, so the answers cannot be marked for training."
            )
        answer = str(message["content"]) + tokenizer.eos_token
        pieces.append((prompt[len(read_so_far) :], False))
        pieces.append((answer, True))
        read_so_far = prompt + answer
    if not pieces:
        raise ValueError("A conversation needs at least one assistant message.")
    return pieces


def tokenize_conversation(
    tokenizer, messages: List[Dict[str, str]], max_length: int
) -> Optional[Dict[str, List[int]]]:
    """Tokenize a conversation, with the loss only on the assistant's answers.

    Parameters
    ----------
    tokenizer : transformers.PreTrainedTokenizerBase
        The model's tokenizer.
    messages : list of dict
        The conversation, ending in or containing assistant messages.
    max_length : int
        Maximum tokens of the whole conversation.

    Returns
    -------
    dict or None
        As ``tokenize_example``: None when nothing to learn is left within
        ``max_length``.
    """
    return _tokenize_pieces(
        tokenizer, conversation_pieces(tokenizer, messages), max_length
    )


def _tokenize_pieces(
    tokenizer, pieces: List[tuple], max_length: int
) -> Optional[Dict[str, List[int]]]:
    """Tokenize text pieces, learning only from the ones marked as learned.

    Each piece is tokenized on its own so it is known exactly which tokens
    belong to it.

    Parameters
    ----------
    tokenizer : transformers.PreTrainedTokenizerBase
        The model's tokenizer.
    pieces : list of tuple
        ``(text, learned)`` pairs, in order.
    max_length : int
        Maximum tokens of the example.

    Returns
    -------
    dict or None
        ``input_ids``, ``attention_mask`` and ``labels``, cut to
        ``max_length``. None when no learned token fits.
    """
    input_ids, labels = [], []
    for text, learned in pieces:
        ids = tokenizer(text, add_special_tokens=False)["input_ids"]
        input_ids += ids
        labels += ids if learned else [IGNORE_INDEX] * len(ids)

    input_ids, labels = input_ids[:max_length], labels[:max_length]
    if all(label == IGNORE_INDEX for label in labels):
        return None
    return {
        "input_ids": input_ids,
        "attention_mask": [1] * len(input_ids),
        "labels": labels,
    }


def downloaded_revision(folder: Union[str, Path]) -> Optional[str]:
    """The commit of a Hugging Face repo downloaded into a folder.

    ``snapshot_download``, which DashAI uses to download models, writes a
    metadata file per downloaded file under ``.cache/huggingface/download``;
    its first line is the commit the file came from.

    Parameters
    ----------
    folder : str or Path
        The folder the repo was downloaded into.

    Returns
    -------
    str or None
        The commit. Several, comma separated, if part of the folder was
        downloaded again from a later commit. None when the folder holds no
        such metadata (it was not downloaded that way, or does not exist).
    """
    commits = set()
    for path in (Path(folder) / ".cache" / "huggingface" / "download").rglob(
        "*.metadata"
    ):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        if lines and lines[0].strip():
            commits.add(lines[0].strip())
    return ",".join(sorted(commits)) or None


def _rows(x: "DashAIDataset") -> List[tuple]:
    """Read the instruction and the context of every row.

    The task hands the inputs in a fixed order: the instruction first, then
    the context when the session chose one.

    Parameters
    ----------
    x : DashAIDataset
        The model's inputs.

    Returns
    -------
    list of tuple
        ``(instruction, context)`` per row; the context is None when the
        session has no context column.
    """
    columns = x.column_names
    instructions = list(x[columns[0]])
    contexts = list(x[columns[1]]) if len(columns) > 1 else [None] * len(instructions)
    return list(zip(instructions, contexts, strict=True))


def _ml(en: str, es: str, pt: str, de: str, zh: str) -> MultilingualString:
    return MultilingualString(en=en, es=es, pt=pt, de=de, zh=zh)


class LoraCausalLMSchema(BaseSchema):
    """Hyperparameters of a language model fine-tuned with a LoRA or QLoRA adapter.

    Shared by every model built on ``LoraCausalLMMixin``. The form shows them
    in this order: first the ones most runs change, then the adapter's, then
    the finer points of the optimization, and last those of the generated
    answers. Every default is what the code did before the hyperparameter
    existed, so a run saved earlier trains the same way again.
    """

    method: schema_field(
        enum_field(
            enum=[LORA, QLORA],
            labels={
                LORA: _ml(
                    "LoRA",
                    "LoRA",
                    "LoRA",
                    "LoRA",
                    "LoRA",
                ),
                QLORA: _ml(
                    "QLoRA (quantized base model, GPU only)",
                    "QLoRA (modelo base cuantizado, solo GPU)",
                    "QLoRA (modelo base quantizado, só GPU)",
                    "QLoRA (quantisiertes Basismodell, nur GPU)",
                    "QLoRA（量化基础模型，仅 GPU）",
                ),
            },
        ),
        placeholder=LORA,
        description=_ml(
            "LoRA trains a small adapter on top of the frozen base model. "
            "QLoRA does the same with the base model quantized (stored in 4 "
            "or 8 bits), which uses less memory but needs an NVIDIA GPU.",
            "LoRA entrena un adaptador pequeño sobre el modelo base congelado. "
            "QLoRA hace lo mismo con el modelo base cuantizado (guardado en 4 "
            "u 8 bits), lo que usa menos memoria pero necesita una GPU NVIDIA.",
            "LoRA treina um adaptador pequeno sobre o modelo base congelado. "
            "QLoRA faz o mesmo com o modelo base quantizado (guardado em 4 ou "
            "8 bits), o que usa menos memória mas precisa de uma GPU NVIDIA.",
            "LoRA trainiert einen kleinen Adapter auf dem eingefrorenen "
            "Basismodell. QLoRA tut dasselbe mit quantisiertem Basismodell "
            "(in 4 oder 8 Bit gespeichert), was weniger Speicher braucht, aber "
            "eine NVIDIA-GPU erfordert.",
            "LoRA 在冻结的基础模型上训练一个小型适配器。QLoRA 做法相同，"
            "但基础模型经过量化（以 4 位或 8 位存储），"
            "占用内存更少，但需要 NVIDIA GPU。",
        ),
        alias=_ml("Method", "Método", "Método", "Methode", "方法"),
    )  # type: ignore
    quantization: schema_field(
        enum_field(
            enum=[QUANT_4BIT, QUANT_8BIT],
            labels={
                QUANT_4BIT: _ml(
                    "4 bits (NF4)",
                    "4 bits (NF4)",
                    "4 bits (NF4)",
                    "4 Bit (NF4)",
                    "4 位（NF4）",
                ),
                QUANT_8BIT: _ml("8 bits", "8 bits", "8 bits", "8 Bit", "8 位"),
            },
        ),
        placeholder=QUANT_4BIT,
        description=_ml(
            "How compressed the base model is loaded with QLoRA. 4 bits uses "
            "the least memory and is the usual choice. 8 bits keeps the base "
            "model closer to the original, but uses more memory and, on older "
            "GPUs, more time.",
            "Qué tan comprimido se carga el modelo base con QLoRA. 4 bits usa "
            "la menor memoria y es lo habitual. 8 bits deja el modelo base más "
            "cerca del original, pero usa más memoria y, en GPU antiguas, más "
            "tiempo.",
            "Quão comprimido o modelo base é carregado com QLoRA. 4 bits usa a "
            "menor memória e é o habitual. 8 bits deixa o modelo base mais "
            "próximo do original, mas usa mais memória e, em GPUs antigas, mais "
            "tempo.",
            "Wie stark komprimiert das Basismodell mit QLoRA geladen wird. "
            "4 Bit braucht am wenigsten Speicher und ist üblich. 8 Bit hält das "
            "Basismodell näher am Original, braucht aber mehr Speicher und auf "
            "älteren GPUs mehr Zeit.",
            "使用 QLoRA 时基础模型加载的压缩程度。4 位占用内存最少，是常用选择。"
            "8 位让基础模型更接近原始模型，但占用更多内存，在较旧的 GPU 上也更慢。",
        ),
        alias=_ml(
            "Quantization", "Cuantización", "Quantização", "Quantisierung", "量化"
        ),
    )  # type: ignore
    num_train_epochs: schema_field(
        int_field(ge=0),
        placeholder=1,
        description=_ml(
            "Passes over the training data. 0 trains nothing and evaluates "
            "the base model as it is, to compare it with a trained adapter.",
            "Pasadas por los datos de entrenamiento. 0 no entrena nada y "
            "evalúa el modelo base tal cual, para compararlo con un adaptador "
            "entrenado.",
            "Passagens pelos dados de treinamento. 0 não treina nada e avalia "
            "o modelo base como está, para compará-lo com um adaptador "
            "treinado.",
            "Durchläufe über die Trainingsdaten. 0 trainiert nichts und "
            "bewertet das Basismodell unverändert, zum Vergleich mit einem "
            "trainierten Adapter.",
            "遍历训练数据的轮数。0 表示不训练，直接评估基础模型，"
            "以便与训练后的适配器比较。",
        ),
        alias=_ml(
            "Num train epochs",
            "Número de épocas",
            "Número de épocas",
            "Anzahl Trainingsepochen",
            "训练轮数",
        ),
    )  # type: ignore
    learning_rate: schema_field(
        float_field(gt=0.0),
        placeholder=2e-4,
        description=_ml(
            "Size of each update of the adapter, before the learning rate "
            "schedule lowers it. Adapters take higher rates than full "
            "fine-tuning.",
            "Tamaño de cada actualización del adaptador, antes de que el "
            "calendario de la tasa de aprendizaje la baje. Los adaptadores "
            "admiten tasas más altas que el ajuste completo.",
            "Tamanho de cada atualização do adaptador, antes que o cronograma "
            "da taxa de aprendizado a reduza. Adaptadores aceitam taxas mais "
            "altas que o ajuste completo.",
            "Größe jeder Aktualisierung des Adapters, bevor der Lernratenplan "
            "sie senkt. Adapter vertragen höhere Raten als ein vollständiges "
            "Fine-Tuning.",
            "适配器每次更新的幅度，在学习率调度降低它之前的值。"
            "适配器可以使用比全量微调更高的学习率。",
        ),
        alias=_ml(
            "Learning rate",
            "Tasa de aprendizaje",
            "Taxa de aprendizado",
            "Lernrate",
            "学习率",
        ),
    )  # type: ignore
    batch_size: schema_field(
        int_field(ge=1),
        placeholder=1,
        description=_ml(
            "Examples trained on together. Memory grows fast with it: the "
            "model scores every token against its whole vocabulary.",
            "Ejemplos con los que se entrena a la vez. La memoria crece rápido "
            "con él: el modelo puntúa cada token contra todo su vocabulario.",
            "Exemplos com os quais se treina ao mesmo tempo. A memória cresce "
            "rápido com ele: o modelo pontua cada token contra todo o seu "
            "vocabulário.",
            "Gemeinsam trainierte Beispiele. Der Speicher wächst schnell damit: "
            "das Modell bewertet jedes Token gegen sein ganzes Vokabular.",
            "一起训练的样本数。内存随之快速增长：模型要用整个词表为每个词元打分。",
        ),
        alias=_ml(
            "Batch size",
            "Tamaño de lote",
            "Tamanho do lote",
            "Stapelgröße",
            "批次大小",
        ),
    )  # type: ignore
    max_length: schema_field(
        int_field(ge=16),
        placeholder=512,
        description=_ml(
            "Maximum tokens of an example (prompt plus response) in training. "
            "Longer examples are cut; more tokens use more memory.",
            "Máximo de tokens de un ejemplo (prompt más respuesta) al "
            "entrenar. Los ejemplos más largos se cortan; más tokens usan más "
            "memoria.",
            "Máximo de tokens de um exemplo (prompt mais resposta) no "
            "treinamento. Exemplos mais longos são cortados; mais tokens usam "
            "mais memória.",
            "Maximale Tokens eines Beispiels (Prompt plus Antwort) im "
            "Training. Längere Beispiele werden gekürzt; mehr Tokens brauchen "
            "mehr Speicher.",
            "训练时单个样本（提示加回答）的最大词元数。更长的样本会被截断；"
            "词元越多占用内存越多。",
        ),
        alias=_ml(
            "Max length",
            "Largo máximo",
            "Comprimento máximo",
            "Maximale Länge",
            "最大长度",
        ),
    )  # type: ignore
    system_prompt: schema_field(
        string_field(),
        placeholder="You are a helpful assistant.",
        description=_ml(
            "Instruction given to the model before every example, in training "
            "and in generation. Leave it empty to use the model's default.",
            "Indicación que recibe el modelo antes de cada ejemplo, al "
            "entrenar y al generar. Déjala vacía para usar la del modelo.",
            "Instrução dada ao modelo antes de cada exemplo, no treinamento e "
            "na geração. Deixe vazia para usar a do modelo.",
            "Anweisung an das Modell vor jedem Beispiel, im Training und beim "
            "Generieren. Leer lassen für die Vorgabe des Modells.",
            "训练和生成时在每个样本前提供给模型的指令。留空则使用模型默认值。",
        ),
        alias=_ml(
            "System prompt",
            "Mensaje de sistema",
            "Mensagem de sistema",
            "Systemanweisung",
            "系统提示",
        ),
    )  # type: ignore
    device: schema_field(
        enum_field(enum=GPU_OR_CPU),
        placeholder=GPU_OR_CPU_PLACEHOLDER,
        description=_ml(
            "Hardware to train and generate on. A language model is very slow on CPU.",
            "Hardware donde se entrena y se genera. Un modelo de lenguaje es "
            "muy lento en CPU.",
            "Hardware onde se treina e se gera. Um modelo de linguagem é "
            "muito lento em CPU.",
            "Hardware für Training und Generierung. Ein Sprachmodell ist auf "
            "der CPU sehr langsam.",
            "用于训练和生成的硬件。语言模型在 CPU 上非常慢。",
        ),
        alias=_ml("Device", "Dispositivo", "Dispositivo", "Gerät", "设备"),
    )  # type: ignore
    lora_r: schema_field(
        int_field(ge=1),
        placeholder=8,
        description=_ml(
            "Rank of the adapter matrices. Higher ranks learn more and take "
            "more memory.",
            "Rango de las matrices del adaptador. Rangos mayores aprenden más "
            "y usan más memoria.",
            "Posto das matrizes do adaptador. Postos maiores aprendem mais e "
            "usam mais memória.",
            "Rang der Adaptermatrizen. Höhere Ränge lernen mehr und brauchen "
            "mehr Speicher.",
            "适配器矩阵的秩。秩越高学习能力越强，占用内存也越多。",
        ),
        alias=_ml("LoRA rank", "Rango LoRA", "Posto LoRA", "LoRA-Rang", "LoRA 秩"),
    )  # type: ignore
    lora_alpha: schema_field(
        int_field(ge=1),
        placeholder=16,
        description=_ml(
            "Scale of the adapter: its update is multiplied by alpha / rank.",
            "Escala del adaptador: su actualización se multiplica por alfa / rango.",
            "Escala do adaptador: sua atualização é multiplicada por alfa / posto.",
            "Skalierung des Adapters: seine Änderung wird mit Alpha / Rang "
            "multipliziert.",
            "适配器的缩放：其更新乘以 alpha / 秩。",
        ),
        alias=_ml("LoRA alpha", "Alfa LoRA", "Alfa LoRA", "LoRA-Alpha", "LoRA alpha"),
    )  # type: ignore
    lora_dropout: schema_field(
        float_field(ge=0.0, le=1.0),
        placeholder=0.05,
        description=_ml(
            "Dropout applied to the adapter's input during training.",
            "Dropout aplicado a la entrada del adaptador al entrenar.",
            "Dropout aplicado à entrada do adaptador no treinamento.",
            "Dropout auf die Eingabe des Adapters während des Trainings.",
            "训练时对适配器输入施加的 dropout。",
        ),
        alias=_ml(
            "LoRA dropout",
            "Dropout LoRA",
            "Dropout LoRA",
            "LoRA-Dropout",
            "LoRA dropout",
        ),
    )  # type: ignore
    target_modules: schema_field(
        enum_field(
            enum=[TARGET_ALL_LINEAR, TARGET_ATTENTION, TARGET_MLP],
            labels={
                TARGET_ALL_LINEAR: _ml(
                    "All linear layers",
                    "Todas las capas lineales",
                    "Todas as camadas lineares",
                    "Alle linearen Schichten",
                    "所有线性层",
                ),
                TARGET_ATTENTION: _ml(
                    "Attention only",
                    "Solo atención",
                    "Só atenção",
                    "Nur Attention",
                    "仅注意力层",
                ),
                TARGET_MLP: _ml("MLP only", "Solo MLP", "Só MLP", "Nur MLP", "仅 MLP"),
            },
        ),
        placeholder=TARGET_ALL_LINEAR,
        description=_ml(
            "Which layers of the base model get an adapter. All linear layers "
            "learns the most. Attention or MLP only train fewer weights and "
            "use a little less memory.",
            "Qué capas del modelo base reciben un adaptador. Todas las capas "
            "lineales es lo que más aprende. Solo atención o solo MLP entrenan "
            "menos pesos y usan un poco menos de memoria.",
            "Quais camadas do modelo base recebem um adaptador. Todas as "
            "camadas lineares é o que mais aprende. Só atenção ou só MLP "
            "treinam menos pesos e usam um pouco menos de memória.",
            "Welche Schichten des Basismodells einen Adapter bekommen. Alle "
            "linearen Schichten lernen am meisten. Nur Attention oder nur MLP "
            "trainieren weniger Gewichte und brauchen etwas weniger Speicher.",
            "基础模型中哪些层加上适配器。所有线性层学得最多；仅注意力层或仅 MLP "
            "训练的权重更少，内存也略少。",
        ),
        alias=_ml(
            "Adapted layers",
            "Capas adaptadas",
            "Camadas adaptadas",
            "Angepasste Schichten",
            "适配的层",
        ),
    )  # type: ignore
    gradient_accumulation_steps: schema_field(
        int_field(ge=1),
        placeholder=8,
        description=_ml(
            "Batches whose gradients are added up before each update. The "
            "update then sees batch size × this many examples, without the "
            "memory of a batch that large.",
            "Lotes cuyos gradientes se suman antes de cada actualización. La "
            "actualización ve entonces tamaño de lote × este número de "
            "ejemplos, sin la memoria de un lote tan grande.",
            "Lotes cujos gradientes são somados antes de cada atualização. A "
            "atualização vê então tamanho do lote × este número de exemplos, "
            "sem a memória de um lote tão grande.",
            "Stapel, deren Gradienten vor jeder Aktualisierung addiert werden. "
            "Die Aktualisierung sieht dann Stapelgröße × diese Anzahl "
            "Beispiele, ohne den Speicher eines so großen Stapels.",
            "在每次更新前累加梯度的批次数。每次更新相当于看到 批次大小 × "
            "该数量 的样本，却不需要那么大批次的内存。",
        ),
        alias=_ml(
            "Gradient accumulation steps",
            "Pasos de acumulación de gradientes",
            "Passos de acumulação de gradientes",
            "Gradientenakkumulationsschritte",
            "梯度累积步数",
        ),
    )  # type: ignore
    max_steps: schema_field(
        int_field(ge=0),
        placeholder=0,
        description=_ml(
            "Stop after this many updates, whatever the number of epochs. 0 "
            "uses the epochs. Useful for a quick try on a large dataset.",
            "Detener tras este número de actualizaciones, sin importar las "
            "épocas. 0 usa las épocas. Sirve para una prueba rápida con un "
            "conjunto grande.",
            "Parar após este número de atualizações, independentemente das "
            "épocas. 0 usa as épocas. Serve para um teste rápido com um "
            "conjunto grande.",
            "Nach so vielen Aktualisierungen anhalten, unabhängig von den "
            "Epochen. 0 nutzt die Epochen. Nützlich für einen schnellen Test "
            "mit einem großen Datensatz.",
            "在这么多次更新后停止，不管轮数是多少。0 表示按轮数训练。"
            "适合在大数据集上快速试一试。",
        ),
        alias=_ml(
            "Max steps",
            "Máximo de pasos",
            "Máximo de passos",
            "Maximale Schritte",
            "最大步数",
        ),
    )  # type: ignore
    lr_scheduler: schema_field(
        enum_field(
            enum=[SCHEDULER_LINEAR, SCHEDULER_COSINE, SCHEDULER_CONSTANT],
            labels={
                SCHEDULER_LINEAR: _ml("Linear", "Lineal", "Linear", "Linear", "线性"),
                SCHEDULER_COSINE: _ml("Cosine", "Coseno", "Cosseno", "Kosinus", "余弦"),
                SCHEDULER_CONSTANT: _ml(
                    "Constant", "Constante", "Constante", "Konstant", "恒定"
                ),
            },
        ),
        placeholder=SCHEDULER_LINEAR,
        description=_ml(
            "How the learning rate changes during training. Linear lowers it "
            "steadily to zero (the usual), cosine lowers it along a smooth "
            "curve, and constant keeps it fixed.",
            "Cómo cambia la tasa de aprendizaje durante el entrenamiento. "
            "Lineal la baja de forma pareja hasta cero (lo habitual), coseno "
            "la baja siguiendo una curva suave y constante la mantiene fija.",
            "Como a taxa de aprendizado muda durante o treinamento. Linear a "
            "reduz de forma constante até zero (o habitual), cosseno a reduz "
            "seguindo uma curva suave e constante a mantém fixa.",
            "Wie sich die Lernrate während des Trainings ändert. Linear senkt "
            "sie gleichmäßig auf null (üblich), Kosinus entlang einer sanften "
            "Kurve, und konstant hält sie fest.",
            "训练过程中学习率如何变化。线性让它均匀降到零（常用），余弦沿平滑曲线下降，"
            "恒定则保持不变。",
        ),
        alias=_ml(
            "Learning rate schedule",
            "Calendario de la tasa de aprendizaje",
            "Cronograma da taxa de aprendizado",
            "Lernratenplan",
            "学习率调度",
        ),
    )  # type: ignore
    warmup_steps: schema_field(
        int_field(ge=0),
        placeholder=0,
        description=_ml(
            "Updates at the start during which the learning rate rises from "
            "zero to its value, to avoid large, unstable changes at the "
            "beginning. 0 starts at the full value.",
            "Actualizaciones al inicio en que la tasa de aprendizaje sube de "
            "cero a su valor, para evitar cambios grandes e inestables al "
            "comienzo. 0 parte con el valor completo.",
            "Atualizações no início em que a taxa de aprendizado sobe de zero "
            "até seu valor, para evitar mudanças grandes e instáveis no "
            "começo. 0 começa com o valor completo.",
            "Aktualisierungen am Anfang, in denen die Lernrate von null auf "
            "ihren Wert steigt, um große, instabile Änderungen zu Beginn zu "
            "vermeiden. 0 beginnt mit dem vollen Wert.",
            "训练开始时学习率从零升到设定值所用的更新次数，用来避免一开始变化过大、"
            "不稳定。0 表示一开始就用完整的值。",
        ),
        alias=_ml(
            "Warmup steps",
            "Pasos de calentamiento",
            "Passos de aquecimento",
            "Aufwärmschritte",
            "预热步数",
        ),
    )  # type: ignore
    weight_decay: schema_field(
        float_field(ge=0.0),
        placeholder=0.0,
        description=_ml(
            "Pulls the adapter's weights slightly toward zero at each update, "
            "which can reduce overfitting. 0 turns it off; 0.01 is a common "
            "value.",
            "Acerca levemente a cero los pesos del adaptador en cada "
            "actualización, lo que puede reducir el sobreajuste. 0 lo apaga; "
            "0,01 es un valor habitual.",
            "Aproxima levemente de zero os pesos do adaptador a cada "
            "atualização, o que pode reduzir o sobreajuste. 0 o desliga; 0,01 "
            "é um valor comum.",
            "Zieht die Gewichte des Adapters bei jeder Aktualisierung leicht "
            "Richtung null, was Überanpassung verringern kann. 0 schaltet es "
            "aus; 0,01 ist ein üblicher Wert.",
            "每次更新时把适配器的权重稍微拉向零，可以减少过拟合。0 表示关闭；"
            "0.01 是常用值。",
        ),
        alias=_ml(
            "Weight decay",
            "Decaimiento de pesos",
            "Decaimento de pesos",
            "Gewichtsverfall",
            "权重衰减",
        ),
    )  # type: ignore
    optimizer: schema_field(
        enum_field(
            enum=[OPTIMIZER_ADAMW, OPTIMIZER_ADAMW_8BIT],
            labels={
                OPTIMIZER_ADAMW: _ml("AdamW", "AdamW", "AdamW", "AdamW", "AdamW"),
                OPTIMIZER_ADAMW_8BIT: _ml(
                    "AdamW 8-bit (GPU only)",
                    "AdamW de 8 bits (solo GPU)",
                    "AdamW de 8 bits (só GPU)",
                    "AdamW 8 Bit (nur GPU)",
                    "8 位 AdamW（仅 GPU）",
                ),
            },
        ),
        placeholder=OPTIMIZER_ADAMW,
        description=_ml(
            "The algorithm that updates the adapter. AdamW is the usual one. "
            "AdamW 8-bit keeps its internal state in 8 bits to save memory; "
            "with a small adapter the saving is small.",
            "El algoritmo que actualiza el adaptador. AdamW es el habitual. "
            "AdamW de 8 bits guarda su estado interno en 8 bits para ahorrar "
            "memoria; con un adaptador pequeño el ahorro es poco.",
            "O algoritmo que atualiza o adaptador. AdamW é o habitual. AdamW "
            "de 8 bits guarda seu estado interno em 8 bits para economizar "
            "memória; com um adaptador pequeno a economia é pouca.",
            "Der Algorithmus, der den Adapter aktualisiert. AdamW ist üblich. "
            "AdamW 8 Bit speichert seinen internen Zustand in 8 Bit, um "
            "Speicher zu sparen; bei einem kleinen Adapter ist die Ersparnis "
            "gering.",
            "更新适配器的算法。AdamW 是常用的。8 位 AdamW 用 8 位保存内部状态以节省"
            "内存；适配器很小时节省不多。",
        ),
        alias=_ml("Optimizer", "Optimizador", "Otimizador", "Optimierer", "优化器"),
    )  # type: ignore
    gradient_checkpointing: schema_field(
        bool_field(),
        placeholder=False,
        description=_ml(
            "Recomputes intermediate values during training instead of keeping "
            "them. It saves memory with long examples or larger batches, at "
            "the cost of more time.",
            "Vuelve a calcular valores intermedios durante el entrenamiento en "
            "vez de guardarlos. Ahorra memoria con ejemplos largos o lotes más "
            "grandes, a cambio de más tiempo.",
            "Recalcula valores intermediários durante o treinamento em vez de "
            "guardá-los. Economiza memória com exemplos longos ou lotes "
            "maiores, ao custo de mais tempo.",
            "Berechnet Zwischenwerte während des Trainings neu, statt sie zu "
            "speichern. Spart Speicher bei langen Beispielen oder größeren "
            "Stapeln, kostet aber mehr Zeit.",
            "训练时重新计算中间值而不是保存它们。在样本较长或批次较大时节省内存，"
            "代价是更多时间。",
        ),
        alias=_ml(
            "Gradient checkpointing",
            "Gradient checkpointing",
            "Gradient checkpointing",
            "Gradient Checkpointing",
            "梯度检查点",
        ),
    )  # type: ignore
    seed: schema_field(
        int_field(ge=0),
        placeholder=42,
        description=_ml(
            "Seed of the random choices: the adapter's starting values, the "
            "order of the examples and the dropout. The same seed and "
            "hyperparameters give the same adapter; another seed shows how "
            "much the result depends on chance.",
            "Semilla de lo aleatorio: los valores iniciales del adaptador, el "
            "orden de los ejemplos y el dropout. Con la misma semilla y los "
            "mismos hiperparámetros se obtiene el mismo adaptador; otra "
            "semilla muestra cuánto depende el resultado del azar.",
            "Semente do que é aleatório: os valores iniciais do adaptador, a "
            "ordem dos exemplos e o dropout. Com a mesma semente e os mesmos "
            "hiperparâmetros obtém-se o mesmo adaptador; outra semente mostra "
            "o quanto o resultado depende do acaso.",
            "Startwert des Zufalls: die Anfangswerte des Adapters, die "
            "Reihenfolge der Beispiele und das Dropout. Gleicher Startwert und "
            "gleiche Hyperparameter ergeben denselben Adapter; ein anderer "
            "zeigt, wie sehr das Ergebnis vom Zufall abhängt.",
            "随机选择的种子：适配器的初始值、样本顺序和 dropout。相同的种子和超参数"
            "得到相同的适配器；换一个种子可以看出结果在多大程度上取决于随机性。",
        ),
        alias=_ml("Seed", "Semilla", "Semente", "Startwert", "随机种子"),
    )  # type: ignore
    max_new_tokens: schema_field(
        int_field(ge=1),
        placeholder=128,
        description=_ml(
            "Maximum tokens of a generated response.",
            "Máximo de tokens de una respuesta generada.",
            "Máximo de tokens de uma resposta gerada.",
            "Maximale Tokens einer generierten Antwort.",
            "生成回答的最大词元数。",
        ),
        alias=_ml(
            "Max new tokens",
            "Máximo de tokens nuevos",
            "Máximo de tokens novos",
            "Maximale neue Tokens",
            "最大新词元数",
        ),
    )  # type: ignore
    generation_batch_size: schema_field(
        int_field(ge=1),
        placeholder=16,
        description=_ml(
            "Rows answered together when the model is scored. Generating "
            "keeps no gradients, so it takes far larger batches than training, "
            "and one row at a time leaves the GPU mostly idle.",
            "Filas que se responden a la vez al evaluar el modelo. Generar no "
            "guarda gradientes, así que admite lotes mucho más grandes que el "
            "entrenamiento, y de a una fila la GPU queda casi ociosa.",
            "Linhas respondidas ao mesmo tempo ao avaliar o modelo. Gerar não "
            "guarda gradientes, então aceita lotes muito maiores que o "
            "treinamento, e uma linha por vez deixa a GPU quase ociosa.",
            "Zeilen, die beim Bewerten des Modells gemeinsam beantwortet "
            "werden. Beim Generieren werden keine Gradienten gespeichert, daher "
            "sind viel größere Stapel als im Training möglich; Zeile für Zeile "
            "bleibt die GPU fast ungenutzt.",
            "评估模型时一起生成回答的行数。生成不保存梯度，因此可以使用比训练大得多的"
            "批次；一次一行会让 GPU 几乎闲置。",
        ),
        alias=_ml(
            "Generation batch size",
            "Tamaño de lote al generar",
            "Tamanho do lote na geração",
            "Stapelgröße beim Generieren",
            "生成批次大小",
        ),
    )  # type: ignore
    log_validation_every_n_epochs: schema_field(
        none_type(int_field(ge=1)),
        placeholder=None,
        description=_ml(
            "Score the validation set every N epochs. Each time generates a "
            "response per validation row, so it is off (None) by default.",
            "Evaluar el conjunto de validación cada N épocas. Cada vez genera "
            "una respuesta por fila de validación, por eso viene apagado "
            "(None).",
            "Avaliar o conjunto de validação a cada N épocas. Cada vez gera "
            "uma resposta por linha de validação, por isso vem desligado "
            "(None).",
            "Validierungsmenge alle N Epochen bewerten. Jedes Mal wird pro "
            "Validierungszeile eine Antwort generiert, daher standardmäßig aus "
            "(None).",
            "每 N 轮评估一次验证集。每次都要为每一行验证数据生成回答，"
            "因此默认关闭（None）。",
        ),
        alias=_ml(
            "Log validation every N epochs",
            "Registrar validación cada N épocas",
            "Registrar validação a cada N épocas",
            "Validierung alle N Epochen protokollieren",
            "每 N 轮记录验证",
        ),
    )  # type: ignore

    rules = [
        Relevance(
            "quantization",
            when=Eq(F("method"), QLORA),
            effect="disable",
            reason=_ml(
                "Only QLoRA loads the base model quantized; LoRA keeps it in "
                "full precision.",
                "Solo QLoRA carga el modelo base cuantizado; LoRA lo deja en "
                "precisión completa.",
                "Só QLoRA carrega o modelo base quantizado; LoRA o mantém em "
                "precisão completa.",
                "Nur QLoRA lädt das Basismodell quantisiert; LoRA behält es in "
                "voller Genauigkeit.",
                "只有 QLoRA 以量化方式加载基础模型；LoRA 保持全精度。",
            ),
        ),
    ]


class _RunProgress(TrainingProgress):
    """What the model does while its engine trains.

    For now: score the validation rows every ``log_validation_every_n_epochs``
    epochs, as the Opus-MT models do through ``MetricsCallback``. The live
    loss (5.1) and the stop request (5.7) will be added here, for every
    engine at once.
    """

    def __init__(self, model: "LoraCausalLMMixin", x_validation, y_validation):
        self.model = model
        self.x_validation = x_validation
        self.y_validation = y_validation

    def on_epoch(self, epoch: int) -> None:
        every = self.model.log_validation_every_n_epochs
        if every and self.x_validation is not None and epoch % every == 0:
            self.model.calculate_metrics(
                split=SplitEnum.VALIDATION,
                level=LevelEnum.EPOCH,
                x_data=self.x_validation,
                y_data=self.y_validation,
                log_index=epoch,
            )


class LoraCausalLMMixin(HFPretrainedDownloadMixin, InstructionTuningModel):
    """A chat language model fine-tuned with a LoRA or QLoRA adapter.

    Subclasses set ``MODEL_NAME`` (the Hugging Face repo of an instruction
    model with a chat template) and ``SCHEMA``. Everything else lives here
    and in the training engine (``ENGINE``).

    The base model is downloaded once into the component's folder, like any
    other downloadable model. A trained run saves only the adapter (a few MB),
    the tokenizer, the hyperparameters and the commit of the base model;
    loading it reads the base model from the download folder again and puts
    the adapter on top.

    Memory: what fills the GPU is not the adapter but the output layer. Every
    token is scored against the whole vocabulary (about 152,000 entries for
    Qwen2.5), and the loss keeps several copies of those scores. Measured on
    Qwen2.5-0.5B in float32: one example of 512 tokens peaks at 4.8 GB, four
    at 13 GB. Hence a batch size of 1 by default, with gradients accumulated
    over several batches before each update.
    """

    MODEL_NAME: str = ""
    TEMP_CHECKPOINT_DIR: str = "DashAI/back/user_models/temp_checkpoints_lora"
    #: What a saved run records besides the adapter: the base model and the
    #: hyperparameters it was trained with.
    INFO_FILE: str = "dashai_lora.json"
    #: The library that loads, trains and runs the model. Not a choice in the
    #: form yet: with a single engine, a selector would only confuse.
    ENGINE: type = TransformersEngine

    def __init__(self, adapter_dir: Optional[str] = None, **kwargs):
        """Load the base model and the adapter through the engine.

        Parameters
        ----------
        adapter_dir : str or None
            A saved run to restore. None starts a new adapter, whose second
            matrix is zero, so before training it leaves the base model's
            answers unchanged.
        **kwargs
            The schema's hyperparameters. One left out takes its default.
        """
        # A run saved or created before a hyperparameter existed does not
        # have it. Its default is what the code did then (the seed, for
        # instance, was fixed at 42), so such a run still loads and trains
        # the same way.
        params = self.validate_and_transform({**self.defaults(), **kwargs})
        if not self.MODEL_NAME:
            raise ValueError(
                f"{self.__class__.__name__} must define a non-empty MODEL_NAME."
            )
        self.params = dict(params)
        self.method = params["method"]
        self.num_train_epochs = params["num_train_epochs"]
        self.max_length = params["max_length"]
        self.system_prompt = params["system_prompt"]
        self.generation_batch_size = params["generation_batch_size"]
        self.max_new_tokens = params["max_new_tokens"]
        self.log_validation_every_n_epochs = params["log_validation_every_n_epochs"]
        self.seed = params["seed"]

        self.engine: TrainingEngine = self.ENGINE()
        self.engine.load(self._pretrained_source(), adapter_dir, self.params)
        #: Commit of the base model the adapter sits on, as downloaded; None
        #: when unknown. ``load`` replaces it with the one the run was
        #: trained on.
        self.base_model_revision = self._downloaded_base_revision()
        self.fitted = adapter_dir is not None
        #: Filled by ``train``: loss per logging step, time and peak memory.
        self.training_summary: Dict = {}

    @property
    def tokenizer(self):
        """The engine's tokenizer, with the model's chat template."""
        return self.engine.tokenizer

    @property
    def model(self):
        """The engine's model object. What it is depends on the engine."""
        return self.engine.model

    @classmethod
    def defaults(cls) -> Dict:
        """The default of every parameter, as the form shows it.

        Returns
        -------
        dict
            Parameter name to its placeholder in the schema.
        """
        return {
            name: field.json_schema_extra["placeholder"]
            for name, field in cls.SCHEMA.model_fields.items()
        }

    def _downloaded_base_revision(self) -> Optional[str]:
        """The commit of the base model in the download folder.

        Returns
        -------
        str or None
            None when it cannot be told, for instance when the base model
            was read from the Hub rather than from the download folder.
        """
        try:
            return downloaded_revision(self._repo_dir(self.MODEL_NAME))
        except Exception:
            # Same as _pretrained_source: the folder may not be resolvable
            # outside a running DashAI. An unknown revision is not an error.
            return None

    def prompts(self, x: "DashAIDataset") -> List[str]:
        """Build the prompt of every row, as the model reads it.

        Parameters
        ----------
        x : DashAIDataset
            The model's inputs: the instruction and, optionally, the context.

        Returns
        -------
        list of str
            One prompt per row.
        """
        return [
            build_prompt(
                self.tokenizer, build_messages(instruction, context, self.system_prompt)
            )
            for instruction, context in _rows(x)
        ]

    def tokenize_data(self, x: "DashAIDataset", y: "DashAIDataset") -> List[Dict]:
        """Tokenize the training rows, with the loss only on the response.

        Parameters
        ----------
        x : DashAIDataset
            The model's inputs: the instruction and, optionally, the context.
        y : DashAIDataset
            The responses.

        Returns
        -------
        list of dict
            One example per row that fits in ``max_length``, with
            ``input_ids``, ``attention_mask`` and ``labels``. ``train`` counts
            the rows left out or cut (see ``count_examples``).
        """
        responses = list(y[y.column_names[0]])
        # Each row is a conversation of a single turn: the same code will
        # train on conversations of several turns (OE5).
        examples = [
            tokenize_conversation(
                self.tokenizer,
                [
                    *build_messages(instruction, context, self.system_prompt),
                    {"role": "assistant", "content": response},
                ],
                self.max_length,
            )
            for (instruction, context), response in zip(
                _rows(x), responses, strict=True
            )
        ]
        return [example for example in examples if example is not None]

    def count_examples(self, n_rows: int, examples: List[Dict]) -> Dict[str, int]:
        """Count what ``max_length`` did to the training rows, and log it.

        Parameters
        ----------
        n_rows : int
            Rows of the training partition.
        examples : list of dict
            What ``tokenize_data`` kept of them.

        Returns
        -------
        dict
            ``examples`` (kept), ``examples_left_out`` (the prompt alone was
            longer than ``max_length``) and ``examples_cut`` (the response was
            cut short).

        Raises
        ------
        ValueError
            If no example is left to train on.
        """
        left_out = n_rows - len(examples)
        # A whole response ends with the end-of-turn token. A cut one does
        # not, so the model learns how that answer starts but not where it
        # ends.
        cut = sum(
            example["labels"][-1] != self.tokenizer.eos_token_id for example in examples
        )
        if not examples:
            raise ValueError(
                "The training partition has no rows to learn from."
                if n_rows == 0
                else f"None of the {n_rows} training rows fits in max_length "
                f"({self.max_length} tokens): each prompt alone is longer. "
                "Raise max_length or shorten the system prompt."
            )
        if left_out:
            logger.warning(
                "%d of %d training rows were left out: their prompt alone is "
                "longer than max_length (%d tokens). Raise max_length to keep "
                "them.",
                left_out,
                n_rows,
                self.max_length,
            )
        if cut:
            logger.warning(
                "%d of %d training rows were cut to max_length (%d tokens): the "
                "model learns how their response starts but not where it ends. "
                "Raise max_length to keep them whole.",
                cut,
                n_rows,
                self.max_length,
            )
        return {
            "examples": len(examples),
            "examples_left_out": left_out,
            "examples_cut": cut,
        }

    def train(
        self,
        x_train: "DashAIDataset",
        y_train: "DashAIDataset",
        x_validation: "DashAIDataset" = None,
        y_validation: "DashAIDataset" = None,
    ):
        """Train the adapter on the training rows.

        With 0 epochs nothing is trained: the model is the base model with an
        adapter that changes nothing, so the run measures the base model.

        Parameters
        ----------
        x_train : DashAIDataset
            The instruction and, optionally, the context of each row.
        y_train : DashAIDataset
            The response of each row.
        x_validation : DashAIDataset, optional
            Validation inputs, scored every ``log_validation_every_n_epochs``
            epochs when that is set.
        y_validation : DashAIDataset, optional
            Validation responses.

        Returns
        -------
        LoraCausalLMMixin
            The model, with its adapter trained.
        """
        self.fitted = True
        if self.num_train_epochs == 0:
            self.training_summary = {"epochs": 0}
            return self

        # The examples are built here, not in the engine: which tokens the
        # model learns from is decided once, the same for every engine.
        examples = self.tokenize_data(x_train, y_train)
        counts = self.count_examples(len(x_train), examples)
        has_validation = x_validation is not None and y_validation is not None
        progress = _RunProgress(
            self,
            x_validation if has_validation else None,
            y_validation if has_validation else None,
        )

        start = time.perf_counter()
        engine_summary = self.engine.train(
            examples,
            self.params,
            resolve_temp_checkpoint_dir(self.TEMP_CHECKPOINT_DIR),
            progress,
        )
        self.training_summary = {
            "epochs": self.num_train_epochs,
            **counts,
            "seconds": round(time.perf_counter() - start, 1),
            **engine_summary,
        }
        return self

    def predict(self, x_pred: "DashAIDataset") -> List[str]:
        """Generate a response per row.

        The generation is greedy (no sampling), so the same model gives the
        same answers and the metrics are reproducible.

        Parameters
        ----------
        x_pred : DashAIDataset
            The instruction and, optionally, the context of each row.

        Returns
        -------
        list of str
            One generated response per row, without the prompt.

        Raises
        ------
        NotFittedError
            If the model was not trained or loaded.
        """
        if not self.fitted:
            raise NotFittedError(
                f"This {self.__class__.__name__} instance is not fitted yet. "
                "Call 'train' with appropriate arguments before using this estimator."
            )
        return self.engine.generate(
            self.prompts(x_pred), self.max_new_tokens, self.generation_batch_size
        )

    def save(self, filename: Union[str, Path]) -> None:
        """Save the adapter, the tokenizer and the hyperparameters.

        The base model is not saved: it stays in the component's download
        folder, and ``load`` reads it from there.

        Parameters
        ----------
        filename : str or Path
            The run's folder.
        """
        save_dir = Path(filename)
        if save_dir.exists() and save_dir.is_file():
            save_dir.unlink()
        save_dir.mkdir(parents=True, exist_ok=True)

        self.engine.save_adapter(save_dir)
        info = {
            "base_model": self.MODEL_NAME,
            # The adapter only fits the exact weights it was trained on: if
            # the repo publishes new ones, its answers change.
            "base_model_revision": self.base_model_revision,
            "params": self.params,
            "fitted": self.fitted,
            "training": self.training_summary,
        }
        (save_dir / self.INFO_FILE).write_text(
            json.dumps(info, indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls, filename: Union[str, Path]):
        """Restore a saved run: the base model plus the saved adapter.

        When the downloaded base model is not the revision the adapter was
        trained on, it still loads, with a warning in the log: the answers
        may differ from the ones the run was scored with. A run saved before
        revisions were recorded loads with an unknown one (None).

        Parameters
        ----------
        filename : str or Path
            A folder written by ``save``.

        Returns
        -------
        LoraCausalLMMixin
            The model, ready to predict.

        Raises
        ------
        ValueError
            If the adapter was trained on another base model.
        """
        info = json.loads((Path(filename) / cls.INFO_FILE).read_text("utf-8"))
        if info["base_model"] != cls.MODEL_NAME:
            raise ValueError(
                f"The adapter in {filename} was trained on {info['base_model']}, "
                f"not on {cls.MODEL_NAME}."
            )
        model = cls(adapter_dir=str(filename), **info["params"])
        trained_on = info.get("base_model_revision")
        downloaded = model.base_model_revision
        if trained_on and downloaded and trained_on != downloaded:
            logger.warning(
                "The adapter in %s was trained on revision %s of %s, but the "
                "downloaded one is revision %s. Its answers may differ from "
                "the ones the run was scored with.",
                filename,
                trained_on,
                cls.MODEL_NAME,
                downloaded,
            )
        model.base_model_revision = trained_on
        model.fitted = info["fitted"]
        model.training_summary = info.get("training", {})
        return model
