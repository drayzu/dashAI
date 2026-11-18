"""DashAI Instruction Tuning Task."""

import math
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Sequence, Union

from DashAI.back.core.utils import MultilingualString
from DashAI.back.tasks.column_roles import ColumnRole, IOColumns
from DashAI.back.tasks.supervised_task import SupervisedTask
from DashAI.back.types.value_types import Text

if TYPE_CHECKING:
    from datasets import DatasetDict

    from DashAI.back.dataloaders.classes.dashai_dataset import DashAIDataset

INSTRUCTION = "instruction"
CONTEXT = "context"
RESPONSE = "response"


def is_empty_text(value: Any) -> bool:
    """Whether a cell holds no text.

    An empty cell of a CSV arrives as None or as a float NaN, depending on how
    the dataset was read; a cell with only spaces is empty too, since a model
    reads nothing in it.

    Parameters
    ----------
    value : Any
        A cell of a text column.

    Returns
    -------
    bool
        True for None, NaN and a string of only whitespace.
    """
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return isinstance(value, str) and not value.strip()


def _rows(count: int) -> str:
    return f"{count} row has" if count == 1 else f"{count} rows have"


class InstructionTuningTask(SupervisedTask):
    """Adapt a language model to answer instructions the way a dataset does.

    Each row is an example of supervised fine-tuning: an instruction, an
    optional context it refers to, and the response the model should learn to
    give. The instruction and the context build the prompt; the response is
    the target, and the only text the model is trained to produce.

    The roles are the task's own rather than the x/y short form, because the
    input is not one column: a dataset in the alpaca layout, for instance,
    brings ``instruction``, ``input`` and ``output``. No role is transformable.
    A language model reads raw text and tokenizes it itself, so the session's
    preprocessing has nothing to do on these columns.

    The system prompt is not a role: it is usually the same for every row, so
    it belongs with the model's parameters.
    """

    DESCRIPTION: str = MultilingualString(
        en=(
            "Adapt a language model to your own examples. Takes an instruction, "
            "optionally a context, and the response the model should learn."
        ),
        es=(
            "Adapta un modelo de lenguaje a tus propios ejemplos. Toma una "
            "instrucción, opcionalmente un contexto, y la respuesta que el "
            "modelo debe aprender."
        ),
        pt=(
            "Adapta um modelo de linguagem aos seus próprios exemplos. Recebe "
            "uma instrução, opcionalmente um contexto, e a resposta que o "
            "modelo deve aprender."
        ),
        de=(
            "Passt ein Sprachmodell an Ihre eigenen Beispiele an. Nimmt eine "
            "Anweisung, optional einen Kontext, und die Antwort, die das Modell "
            "lernen soll."
        ),
        zh="使用你自己的示例调整语言模型。接受一条指令、可选的上下文，以及模型应学习的回答。",
    )
    ICON: str = "Psychology"
    DISPLAY_NAME: str = MultilingualString(
        en="Instruction fine-tuning",
        es="Ajuste fino por instrucciones",
        pt="Ajuste fino por instruções",
        de="Feinabstimmung mit Anweisungen",
        zh="指令微调",
    )

    COLUMN_ROLES = (
        ColumnRole(
            name=INSTRUCTION,
            label=MultilingualString(
                en="Instruction",
                es="Instrucción",
                pt="Instrução",
                de="Anweisung",
                zh="指令",
            ),
            description=MultilingualString(
                en="What is asked of the model, for example a question or a task.",
                es="Lo que se le pide al modelo, por ejemplo una pregunta o una tarea.",
                pt="O que se pede ao modelo, por exemplo uma pergunta ou uma tarefa.",
                de="Was vom Modell verlangt wird, zum Beispiel eine Frage.",
                zh="向模型提出的要求，例如一个问题或一项任务。",
            ),
            types=(Text,),
            min=1,
            max=1,
            # Dolly and Alpaca call it "instruction"; prompt/completion and
            # question/answer datasets, the other two.
            suggested_names=("instruction", "prompt", "question"),
        ),
        ColumnRole(
            name=CONTEXT,
            label=MultilingualString(
                en="Context",
                es="Contexto",
                pt="Contexto",
                de="Kontext",
                zh="上下文",
            ),
            description=MultilingualString(
                en="Optional text the instruction refers to, such as a document.",
                es="Texto opcional al que alude la instrucción, como un documento.",
                pt="Texto opcional ao qual a instrução se refere, como um documento.",
                de="Optionaler Text, auf den sich die Anweisung bezieht.",
                zh="指令所涉及的可选文本，例如一份文档。",
            ),
            types=(Text,),
            min=0,
            max=1,
            # Dolly calls it "context"; Alpaca, "input".
            suggested_names=("context", "input"),
        ),
        ColumnRole(
            name=RESPONSE,
            label=MultilingualString(
                en="Response",
                es="Respuesta",
                pt="Resposta",
                de="Antwort",
                zh="回答",
            ),
            description=MultilingualString(
                en="The answer the model should learn to give.",
                es="La respuesta que el modelo debe aprender a dar.",
                pt="A resposta que o modelo deve aprender a dar.",
                de="Die Antwort, die das Modell lernen soll.",
                zh="模型应学会给出的回答。",
            ),
            types=(Text,),
            min=1,
            max=1,
            # Dolly calls it "response"; Alpaca, "output".
            suggested_names=("response", "output", "answer", "completion"),
        ),
    )

    # The text metrics translation already scores with. A metric on the
    # validation loss, such as perplexity, comes with the models.
    COMPATIBLE_COMPONENTS = ["Bleu", "Chrf"]

    @classmethod
    def io_roles(cls) -> Dict[str, List[str]]:
        """The instruction and the context feed the inputs, the response the output."""
        return {"inputs": [INSTRUCTION, CONTEXT], "outputs": [RESPONSE]}

    def io_columns(self, roles: Mapping[str, Sequence]) -> IOColumns:
        """The instruction first, then the context when there is one."""
        return IOColumns(
            inputs=list(roles.get(INSTRUCTION) or []) + list(roles.get(CONTEXT) or []),
            outputs=list(roles.get(RESPONSE) or []),
        )

    def roles_from_io(
        self, input_columns: Sequence, output_columns: Sequence
    ) -> Dict[str, list]:
        """The roles that a model's input and output came from.

        The instruction is always the first input, so a second one can only be
        the context.
        """
        inputs = list(input_columns or [])
        return {
            INSTRUCTION: inputs[:1],
            CONTEXT: inputs[1:],
            RESPONSE: list(output_columns or []),
        }

    def prepare_for_task(
        self,
        dataset: Union["DatasetDict", "DashAIDataset"],
        input_columns: List[str],
        output_columns: List[str] | None = None,
    ) -> "DashAIDataset":
        """Validate the columns, then refuse rows the model cannot learn from.

        Every row needs an instruction and a response: without the first there
        is nothing to answer, without the second nothing to learn. A training
        run prepares its dataset before it builds the model, so a dataset with
        such rows fails here, saying how many there are, instead of after the
        base model was loaded. The context may be empty: the role is optional.

        Parameters
        ----------
        dataset : DatasetDict or DashAIDataset
            The dataset to prepare.
        input_columns : list of str
            The instruction column, then the context column when there is one.
        output_columns : list of str, optional
            The response column.

        Returns
        -------
        DashAIDataset
            The validated dataset.

        Raises
        ------
        ValueError
            If some rows have an empty instruction or an empty response, or
            the columns do not fit the roles (see ``BaseTask``).
        """
        prepared = super().prepare_for_task(dataset, input_columns, output_columns)
        roles = self.roles_from_io(input_columns, output_columns or [])
        problems = []
        for role in (INSTRUCTION, RESPONSE):
            for column in roles[role]:
                empty = sum(is_empty_text(value) for value in prepared[column])
                if empty:
                    problems.append(f"{_rows(empty)} no {role} (column '{column}')")
        if problems:
            raise ValueError(
                f"{' and '.join(problems)}. The model cannot learn from a row "
                "without both: remove or fill those rows in the dataset. An empty "
                "context is fine."
            )
        return prepared
