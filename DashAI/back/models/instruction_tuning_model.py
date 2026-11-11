from DashAI.back.models.supervised_model import SupervisedModel


class InstructionTuningModel(SupervisedModel):
    """Base class for language models fine-tuned on instructions.

    The model is trained with ``x`` holding the instruction and, when the
    session chose one, the context, in that order (see
    ``InstructionTuningTask.io_columns``), and ``y`` holding the response.
    ``predict`` returns one generated response per row, as text, so the
    task's text metrics (BLEU, chrF) compare it with the reference response.

    Concrete models must implement ``save``, ``load``, ``train`` and
    ``predict``. Compatible with ``InstructionTuningTask``.
    """

    COMPATIBLE_COMPONENTS = ["InstructionTuningTask"]
