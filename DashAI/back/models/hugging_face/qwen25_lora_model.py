"""Qwen2.5 Instruct fine-tuned with a LoRA or QLoRA adapter."""

from DashAI.back.core.utils import MultilingualString
from DashAI.back.models.hugging_face.base_lora_causal_lm import (
    LoraCausalLMMixin,
    LoraCausalLMSchema,
)


class Qwen25_05BInstructLoRA(LoraCausalLMMixin):  # noqa: N801
    """Qwen2.5 0.5B Instruct, fine-tuned on your instructions with LoRA or QLoRA.

    The smallest Qwen2.5 chat model (about 500 million parameters). In
    float32 the base model takes about 2 GB, so a LoRA adapter trains on a
    GPU with 8 GB, and QLoRA brings the base under 1 GB.

    These are the full-precision weights (safetensors), not the GGUF file the
    generative ``Qwen25_05BInstruct`` uses: llama.cpp can run a model but not
    train one.

    References
    ----------
    - Qwen Team (2024). "Qwen2.5 Technical Report."
      https://arxiv.org/abs/2412.15115
    - Hu et al. (2021). "LoRA: Low-Rank Adaptation of Large Language Models."
      https://arxiv.org/abs/2106.09685
    - Dettmers et al. (2023). "QLoRA: Efficient Finetuning of Quantized LLMs."
      https://arxiv.org/abs/2305.14314
    - https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct
    """

    MODEL_NAME: str = "Qwen/Qwen2.5-0.5B-Instruct"
    TEMP_CHECKPOINT_DIR: str = (
        "DashAI/back/user_models/temp_checkpoints_qwen25_05b_instruct_lora"
    )
    SCHEMA = LoraCausalLMSchema
    DOWNLOAD_SIZE_BYTES: int = 1_000_000_000
    COLOR: str = "#2e7d32"
    ICON: str = "Psychology"
    DISPLAY_NAME = MultilingualString(
        en="Qwen2.5 0.5B Instruct (LoRA)",
        es="Qwen2.5 0.5B Instruct (LoRA)",
        pt="Qwen2.5 0.5B Instruct (LoRA)",
        de="Qwen2.5 0.5B Instruct (LoRA)",
        zh="Qwen2.5 0.5B Instruct（LoRA）",
    )
    DESCRIPTION = MultilingualString(
        en=(
            "Small Qwen2.5 chat model, adapted to your examples by training a "
            "LoRA adapter (or QLoRA, with the base model in 4 bits). Only the "
            "adapter is saved. Download its weights from Hugging Face before "
            "use (internet required)."
        ),
        es=(
            "Modelo de chat Qwen2.5 pequeño, adaptado a tus ejemplos "
            "entrenando un adaptador LoRA (o QLoRA, con el modelo base en 4 "
            "bits). Solo se guarda el adaptador. Descarga sus pesos de "
            "Hugging Face antes de usarlo (requiere internet)."
        ),
        pt=(
            "Modelo de chat Qwen2.5 pequeno, adaptado aos seus exemplos "
            "treinando um adaptador LoRA (ou QLoRA, com o modelo base em 4 "
            "bits). Só o adaptador é salvo. Baixe seus pesos do Hugging Face "
            "antes de usar (requer internet)."
        ),
        de=(
            "Kleines Qwen2.5-Chatmodell, an Ihre Beispiele angepasst durch "
            "das Training eines LoRA-Adapters (oder QLoRA, mit dem "
            "Basismodell in 4 Bit). Nur der Adapter wird gespeichert. Laden "
            "Sie die Gewichte vor der Nutzung von Hugging Face herunter "
            "(Internet erforderlich)."
        ),
        zh=(
            "小型 Qwen2.5 对话模型，通过训练 LoRA 适配器（或 QLoRA，"
            "基础模型为 4 位）适配你的示例。只保存适配器。"
            "使用前需从 Hugging Face 下载权重（需要网络）。"
        ),
    )
