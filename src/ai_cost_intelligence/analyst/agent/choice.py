"""The model a conversation uses, as the terminal sees it, whatever provides it.

The terminal never reads a particular model's attributes. It asks the choice for its
LangChain chat model, a line describing it, whether it is hosted, and, after each turn, a
line saying why the last request failed, if one did. A hosted choice also says what it will
be sent, and creates its client only when `connect` is called, after the user has agreed;
a scripted choice contacts nothing and has nothing to connect.
"""

from langchain_core.language_models.chat_models import BaseChatModel

from ai_cost_intelligence.analyst.render import escape

from .scripted import ScriptFileModel

__all__ = ["HostedInputRefused", "ModelChoice", "ProviderUnavailable", "ScriptedChoice"]


class ProviderUnavailable(Exception):
    """A hosted provider cannot be used, such as when no credentials are found. Nothing
    was sent. The message is safe to show: it holds no credential or service text."""


class HostedInputRefused(Exception):
    """A hosted model was chosen for an input not declared synthetic. Nothing was sent."""


class ModelChoice:
    """A model for one run of the command.

    `chat` is the chat model the agent uses, and `label` describes it in one line.
    `hosted` is true when requests leave the machine; then `provider` names where they go,
    `details` lists what a user should know before agreeing, and `connect` creates the
    client, raising ProviderUnavailable when it cannot. `opened(requests)` is told how
    many requests the conversation made before this run. `take_problem` returns, once, a
    line about the last failed request.
    """

    chat: BaseChatModel
    label: str
    hosted: bool = False
    provider: str = ""

    def details(self) -> list[str]:
        return []

    def connect(self) -> None:
        """Create what requests need. A choice that contacts nothing needs nothing."""

    def opened(self, requests: int) -> None:
        """Told how many requests the conversation made before this run."""

    def take_problem(self) -> str | None:
        return None


class ScriptedChoice(ModelChoice):
    """A scripted model read from a file. It contacts nothing."""

    def __init__(self, model: ScriptFileModel, source: str) -> None:
        self.model = model
        self.chat = model
        self.source = source
        self.label = (
            f"scripted, from {escape(source)}. It plays a fixed script and contacts no model "
            "service; its answers are checked like any model's."
        )

    def opened(self, requests: int) -> None:
        # The script answers the conversation's requests in order, earlier runs' included.
        self.model.offset = requests

    def take_problem(self) -> str | None:
        problem, self.model.problem = self.model.problem, None
        return None if problem is None else f"Scripted model: {escape(problem)}"
