"""Shared base for language models fine-tuned with LoRA or QLoRA adapters.

The training follows the same steps as the Opus-MT translation models
(``base_opus_mt_transformer.py``): tokenize, train with a Hugging Face
``Trainer``, generate in ``predict``. What changes is that the model is a
causal language model (a chat model such as Qwen2.5-Instruct) and that only a
small LoRA adapter is trained and saved, never the base weights.

How an example becomes training data:

1. The instruction and the optional context become a user message, and the
   system prompt (a model parameter) a system message.
2. The tokenizer's chat template turns the messages into the prompt text the
   model was instruction-tuned with, ending where the assistant's answer
   starts.
3. The response, followed by the end-of-turn token, is appended to the prompt.
4. The labels copy the tokens, but the prompt's are replaced by -100, the
   value PyTorch's cross-entropy ignores. So the loss only measures how well
   the model produces the response: it is never trained to write prompts.
"""

import json
import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Union

from sklearn.exceptions import NotFittedError

from DashAI.back.core.schema_fields import (
    BaseSchema,
    enum_field,
    float_field,
    int_field,
    none_type,
    schema_field,
    string_field,
)
from DashAI.back.core.utils import MultilingualString
from DashAI.back.dependencies.downloads.downloadable import HFPretrainedDownloadMixin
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

LORA = "LoRA"
QLORA = "QLoRA"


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
    prompt_ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
    response_ids = tokenizer(
        str(response) + tokenizer.eos_token, add_special_tokens=False
    )["input_ids"]

    input_ids = (prompt_ids + response_ids)[:max_length]
    labels = ([IGNORE_INDEX] * len(prompt_ids) + response_ids)[:max_length]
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
    """Parameters of a language model fine-tuned with a LoRA or QLoRA adapter.

    Shared by every model built on ``LoraCausalLMMixin``. The training
    parameters come first, then the adapter's, then those of the generated
    answers.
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
                    "QLoRA (4-bit base model, GPU only)",
                    "QLoRA (modelo base en 4 bits, solo GPU)",
                    "QLoRA (modelo base em 4 bits, só GPU)",
                    "QLoRA (Basismodell in 4 Bit, nur GPU)",
                    "QLoRA（4 位基础模型，仅 GPU）",
                ),
            },
        ),
        placeholder=LORA,
        description=_ml(
            "LoRA trains a small adapter on top of the frozen base model. "
            "QLoRA does the same with the base model loaded in 4 bits, which "
            "uses less memory but needs an NVIDIA GPU.",
            "LoRA entrena un adaptador pequeño sobre el modelo base congelado. "
            "QLoRA hace lo mismo con el modelo base cargado en 4 bits, lo que "
            "usa menos memoria pero necesita una GPU NVIDIA.",
            "LoRA treina um adaptador pequeno sobre o modelo base congelado. "
            "QLoRA faz o mesmo com o modelo base carregado em 4 bits, o que "
            "usa menos memória mas precisa de uma GPU NVIDIA.",
            "LoRA trainiert einen kleinen Adapter auf dem eingefrorenen "
            "Basismodell. QLoRA tut dasselbe mit dem in 4 Bit geladenen "
            "Basismodell, was weniger Speicher braucht, aber eine NVIDIA-GPU "
            "erfordert.",
            "LoRA 在冻结的基础模型上训练一个小型适配器。QLoRA 做法相同，"
            "但基础模型以 4 位加载，占用内存更少，但需要 NVIDIA GPU。",
        ),
        alias=_ml("Method", "Método", "Método", "Methode", "方法"),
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
    learning_rate: schema_field(
        float_field(gt=0.0),
        placeholder=2e-4,
        description=_ml(
            "Initial learning rate of the AdamW optimizer. Adapters take "
            "higher rates than full fine-tuning.",
            "Tasa de aprendizaje inicial del optimizador AdamW. Los "
            "adaptadores admiten tasas más altas que el ajuste completo.",
            "Taxa de aprendizado inicial do otimizador AdamW. Adaptadores "
            "aceitam taxas mais altas que o ajuste completo.",
            "Anfängliche Lernrate des AdamW-Optimierers. Adapter vertragen "
            "höhere Raten als ein vollständiges Fine-Tuning.",
            "AdamW 优化器的初始学习率。适配器可以使用比全量微调更高的学习率。",
        ),
        alias=_ml(
            "Learning rate",
            "Tasa de aprendizaje",
            "Taxa de aprendizado",
            "Lernrate",
            "学习率",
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
    seed: schema_field(
        int_field(ge=0),
        placeholder=42,
        description=_ml(
            "Seed of the random choices: the adapter's starting values, the "
            "order of the examples and the dropout. The same seed and "
            "parameters give the same adapter; another seed shows how much "
            "the result depends on chance.",
            "Semilla de lo aleatorio: los valores iniciales del adaptador, el "
            "orden de los ejemplos y el dropout. Con la misma semilla y los "
            "mismos parámetros se obtiene el mismo adaptador; otra semilla "
            "muestra cuánto depende el resultado del azar.",
            "Semente do que é aleatório: os valores iniciais do adaptador, a "
            "ordem dos exemplos e o dropout. Com a mesma semente e os mesmos "
            "parâmetros obtém-se o mesmo adaptador; outra semente mostra o "
            "quanto o resultado depende do acaso.",
            "Startwert des Zufalls: die Anfangswerte des Adapters, die "
            "Reihenfolge der Beispiele und das Dropout. Gleicher Startwert und "
            "gleiche Parameter ergeben denselben Adapter; ein anderer zeigt, "
            "wie sehr das Ergebnis vom Zufall abhängt.",
            "随机选择的种子：适配器的初始值、样本顺序和 dropout。相同的种子和参数"
            "得到相同的适配器；换一个种子可以看出结果在多大程度上取决于随机性。",
        ),
        alias=_ml("Seed", "Semilla", "Semente", "Startwert", "随机种子"),
    )  # type: ignore


class LoraCausalLMMixin(HFPretrainedDownloadMixin, InstructionTuningModel):
    """A chat language model fine-tuned with a LoRA or QLoRA adapter.

    Subclasses set ``MODEL_NAME`` (the Hugging Face repo of an instruction
    model with a chat template) and ``SCHEMA``. Everything else lives here.

    The base model is downloaded once into the component's folder, like any
    other downloadable model. A trained run saves only the adapter (a few MB),
    the tokenizer, the parameters and the commit of the base model; loading
    it reads the base model from the download folder again and puts the
    adapter on top.

    Precision: the trainable path uses bfloat16 on GPUs that compute in it
    natively (Ampere and newer) and float32 everywhere else. float16 is not
    used: it overflows easily in training and is not faster on older GPUs
    such as Pascal, which have no tensor cores.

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
    #: parameters it was trained with.
    INFO_FILE: str = "dashai_lora.json"

    def __init__(self, adapter_dir: Optional[str] = None, **kwargs):
        """Load the tokenizer, the base model and the adapter.

        Parameters
        ----------
        adapter_dir : str or None
            A saved run to restore. None starts a new adapter, whose second
            matrix is zero, so before training it leaves the base model's
            answers unchanged.
        **kwargs
            The schema's parameters. One left out takes its default.
        """
        # A run saved or created before a parameter existed does not have it.
        # Its default is what the code did then (the seed, for instance, was
        # fixed at 42), so such a run still loads and trains the same way.
        params = self.validate_and_transform({**self.defaults(), **kwargs})
        if not self.MODEL_NAME:
            raise ValueError(
                f"{self.__class__.__name__} must define a non-empty MODEL_NAME."
            )
        self.params = dict(params)
        self.method = params["method"]
        self.num_train_epochs = params["num_train_epochs"]
        self.batch_size = params["batch_size"]
        self.gradient_accumulation_steps = params["gradient_accumulation_steps"]
        self.learning_rate = params["learning_rate"]
        self.max_length = params["max_length"]
        self.system_prompt = params["system_prompt"]
        self.generation_batch_size = params["generation_batch_size"]
        self.max_new_tokens = params["max_new_tokens"]
        self.log_validation_every_n_epochs = params["log_validation_every_n_epochs"]
        self.seed = params["seed"]
        self.device = self._resolve_device(params["device"])

        from transformers import AutoTokenizer

        # A saved run keeps its own tokenizer, so the chat template it was
        # trained with travels with it.
        self.tokenizer = AutoTokenizer.from_pretrained(
            adapter_dir or self._pretrained_source()
        )
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token

        self.model = self._load_model(adapter_dir, params)
        #: Commit of the base model the adapter sits on, as downloaded; None
        #: when unknown. ``load`` replaces it with the one the run was
        #: trained on.
        self.base_model_revision = self._downloaded_base_revision()
        self.fitted = adapter_dir is not None
        #: Filled by ``train``: loss per logging step, time and peak memory.
        self.training_summary: Dict = {}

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
                "QLoRA loads the base model in 4 bits with bitsandbytes, which "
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

    def _load_model(self, adapter_dir: Optional[str], params: dict):
        """Load the base model and put an adapter on it.

        Parameters
        ----------
        adapter_dir : str or None
            A saved adapter to load. None creates a new one.
        params : dict
            The validated parameters, for the adapter's rank, alpha and
            dropout.

        Returns
        -------
        peft.PeftModel
            The base model, frozen, with the adapter on top.
        """
        from peft import LoraConfig, PeftModel, get_peft_model
        from transformers import AutoModelForCausalLM, set_seed

        load_kwargs = {"dtype": self._dtype()}
        if self.method == QLORA:
            from transformers import BitsAndBytesConfig

            load_kwargs["quantization_config"] = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                bnb_4bit_compute_dtype=self._dtype(),
            )
            # A 4-bit model cannot be moved after loading: it is placed on
            # the GPU as it loads.
            load_kwargs["device_map"] = {"": 0}

        base = AutoModelForCausalLM.from_pretrained(
            self._pretrained_source(), **load_kwargs
        )

        if adapter_dir is not None:
            return PeftModel.from_pretrained(base, adapter_dir)

        if self.method == QLORA:
            from peft import prepare_model_for_kbit_training

            # Keeps the layer norms in full precision and lets gradients flow
            # through the frozen 4-bit layers to the adapter.
            base = prepare_model_for_kbit_training(
                base, use_gradient_checkpointing=False
            )

        config = LoraConfig(
            r=params["lora_r"],
            lora_alpha=params["lora_alpha"],
            lora_dropout=params["lora_dropout"],
            # Every linear layer of the transformer blocks (attention and
            # MLP), whatever the architecture calls them. The output layer is
            # left out.
            target_modules="all-linear",
            task_type="CAUSAL_LM",
        )
        # The adapter's first matrix starts at random values. The Trainer
        # seeds itself only once it is created, after this, so without this
        # line the same parameters would start from a different adapter.
        set_seed(params["seed"])
        return get_peft_model(base, config)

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
        examples = [
            tokenize_example(self.tokenizer, prompt, response, self.max_length)
            for prompt, response in zip(self.prompts(x), responses, strict=True)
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
        import torch

        self.fitted = True
        if self.num_train_epochs == 0:
            self.training_summary = {"epochs": 0}
            return self

        from datasets import Dataset
        from transformers import DataCollatorForSeq2Seq, Trainer, TrainingArguments

        from DashAI.back.models.hugging_face.metrics_callback import MetricsCallback

        self.tokenizer.padding_side = "right"
        examples = self.tokenize_data(x_train, y_train)
        counts = self.count_examples(len(x_train), examples)
        dataset = Dataset.from_list(examples)

        output_root = resolve_temp_checkpoint_dir(self.TEMP_CHECKPOINT_DIR)
        output_root.mkdir(parents=True, exist_ok=True)
        run_output_dir = tempfile.mkdtemp(
            prefix=f"{self.__class__.__name__.lower()}_", dir=str(output_root)
        )

        has_validation = x_validation is not None and y_validation is not None
        # Only the validation scores, and only if asked: scoring generates one
        # response per row, which for the training rows would cost more than
        # the training itself.
        metrics_callback = MetricsCallback(
            model_instance=self,
            x_train=x_train,
            y_train=y_train,
            x_val=x_validation,
            y_val=y_validation,
            total_epochs=self.num_train_epochs,
            log_training_every_n_epochs=None,
            log_training_every_n_steps=None,
            log_val_every_n_epochs=(
                self.log_validation_every_n_epochs if has_validation else None
            ),
            log_val_every_n_steps=None,
        )

        args = TrainingArguments(
            output_dir=run_output_dir,
            num_train_epochs=self.num_train_epochs,
            per_device_train_batch_size=self.batch_size,
            gradient_accumulation_steps=self.gradient_accumulation_steps,
            learning_rate=self.learning_rate,
            # The learning rate falls linearly to zero (the Trainer's default).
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
            seed=self.seed,
        )
        trainer = Trainer(
            model=self.model,
            args=args,
            train_dataset=dataset,
            # Pads each batch to its longest example; the labels are padded
            # with -100, so padding never counts in the loss either.
            data_collator=DataCollatorForSeq2Seq(
                self.tokenizer, padding=True, label_pad_token_id=IGNORE_INDEX
            ),
            callbacks=[metrics_callback],
        )

        if self.device == "GPU":
            torch.cuda.reset_peak_memory_stats()
        start = time.perf_counter()
        try:
            trainer.train()
        finally:
            shutil.rmtree(run_output_dir, ignore_errors=True)

        self.training_summary = {
            "epochs": self.num_train_epochs,
            **counts,
            "seconds": round(time.perf_counter() - start, 1),
            "peak_gpu_memory_mb": (
                round(torch.cuda.max_memory_allocated() / 2**20)
                if self.device == "GPU"
                else None
            ),
            "loss": [
                {"step": entry["step"], "epoch": entry["epoch"], "loss": entry["loss"]}
                for entry in trainer.state.log_history
                if "loss" in entry
            ],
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
        import torch

        if not self.fitted:
            raise NotFittedError(
                f"This {self.__class__.__name__} instance is not fitted yet. "
                "Call 'train' with appropriate arguments before using this estimator."
            )

        # A 4-bit model was placed on the GPU as it loaded and cannot move.
        if self.method != QLORA:
            self.model.to("cuda" if self.device == "GPU" else "cpu")
        self.model.eval()
        prompts = self.prompts(x_pred)
        responses = []
        # Left padding, so every prompt in a batch ends right where the
        # generation starts. Put back afterwards: validation during training
        # calls this between two training steps, which pad on the right.
        padding_side = self.tokenizer.padding_side
        self.tokenizer.padding_side = "left"
        try:
            for start in range(0, len(prompts), self.generation_batch_size):
                batch = self.tokenizer(
                    prompts[start : start + self.generation_batch_size],
                    return_tensors="pt",
                    padding=True,
                    add_special_tokens=False,
                ).to(self.model.device)
                with torch.no_grad():
                    generated = self.model.generate(
                        **batch,
                        max_new_tokens=self.max_new_tokens,
                        do_sample=False,
                        pad_token_id=self.tokenizer.pad_token_id,
                    )
                # The output repeats the prompt: keep only what was generated.
                new_tokens = generated[:, batch["input_ids"].shape[1] :]
                responses.extend(
                    text.strip()
                    for text in self.tokenizer.batch_decode(
                        new_tokens, skip_special_tokens=True
                    )
                )
        finally:
            self.tokenizer.padding_side = padding_side
        return responses

    def save(self, filename: Union[str, Path]) -> None:
        """Save the adapter, the tokenizer and the parameters.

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

        # On a PEFT model this writes only the adapter's weights.
        self.model.save_pretrained(save_dir)
        self.tokenizer.save_pretrained(save_dir)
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
