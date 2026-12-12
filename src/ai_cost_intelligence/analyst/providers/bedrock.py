"""The Amazon Bedrock adapter: LangChain's ChatBedrockConverse, configured and guarded.

The chat model is built offline from a checked `BedrockConfig`: the model or profile, the
Region, its declared foundation model, 4096 output tokens, tool choice `auto`, thinking
off, temperature only where the model documents it, no streaming and no response cache.
It holds no credential, and its control-plane client refuses every call, so a profile's
foundation model is never looked up through AWS.

The runtime client is created by `BedrockChoice.connect`, which the terminal calls only
after the input is found synthetic and the user has agreed. It resolves credentials through
AWS's standard chain, for the given Region, with endpoint URLs configured in the
environment ignored, explicit connect and read timeouts, and exactly one attempt per
request: botocore's `total_max_attempts` is 1, LangChain's retries are unset and the graph
never retries.

Every response is checked before anything keeps it or any tool runs. Its raw body is
refused, unparsed, when it is too large, not UTF-8, nested too deeply, or holds a number
that is not finite or an integer beyond 64 bits, and once read when a string or member name
holds a lone surrogate escape such as `\\ud800`, which is not Unicode text and could not be
stored as it was used. The parsed response must have the shape the graph expects, with the
same checks on its values, since a stub or library may hand over a parsed response
directly. A response refused here is a definite failure: it came back, and is not used.

Failures are sorted by what is known about the request:

- definite: Bedrock answered with an error, the response could not be used, or the
  request was never sent (no credentials, no connection opened, parameters refused by the
  SDK). It raises `ModelError`;
- unknown: the request may have reached Bedrock, as when the read times out or the
  connection drops. It raises `OutcomeUnknown`, and the graph counts the request as one
  whose outcome is unknown and never sends it again.

Either way `problem` holds one line for the user, built from the error's code, HTTP
status and request id and a fixed hint. Service messages can name accounts and resources,
so they are never shown, and no exception text reaches the model.
"""

import re
from collections.abc import Sequence
from typing import Any

import boto3
from botocore import exceptions as aws
from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from ai_cost_intelligence.analyst import bounded_json
from ai_cost_intelligence.analyst.agent.choice import ModelChoice, ProviderUnavailable
from ai_cost_intelligence.analyst.agent.graph import ModelError
from ai_cost_intelligence.analyst.render import escape

from .bedrock_config import (
    CONNECT_TIMEOUT_SECONDS,
    MAX_ATTEMPTS,
    MAX_RESPONSE_BYTES,
    READ_TIMEOUT_SECONDS,
    VERIFIED_ON,
    BedrockConfig,
)

__all__ = [
    "BedrockChatModel",
    "BedrockChoice",
    "OutcomeUnknown",
    "ResponseRefused",
    "client_config",
]

SERVICE = "bedrock-runtime"
OPERATION = "Converse"
_EVENTS = f"{SERVICE}.{OPERATION}"
_TOKEN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_BLOCKS = frozenset({"text", "toolUse", "reasoningContent"})


class ResponseRefused(ModelError):
    """A response came back from Bedrock that cannot be used safely."""


class OutcomeUnknown(Exception):
    """A request failed in a way that does not show whether Bedrock received it."""


def client_config(region: str) -> Config:
    """The botocore configuration of the runtime client: one attempt, explicit timeouts,
    and no endpoint taken from the environment."""
    return Config(
        region_name=region,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        read_timeout=READ_TIMEOUT_SECONDS,
        retries={"total_max_attempts": MAX_ATTEMPTS, "mode": "standard"},
        ignore_configured_endpoint_urls=True,
    )


class _NoControlPlane:
    """Stands in for the Bedrock control-plane client, which this program never calls."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"this program makes no Bedrock control-plane call ({name})")


class _DeferredClient:
    """The runtime client, which exists only once the user has agreed to send requests."""

    def __init__(self) -> None:
        self.client: Any = None

    def converse(self, **params: Any) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("no request is sent before the hosted-data check has passed")
        return self.client.converse(**params)


class BedrockChatModel(ChatBedrockConverse):
    """ChatBedrockConverse with tool choice `auto`, sorted failures and plain responses."""

    problem: str | None = Field(default=None, exclude=True)
    """One line about the last failed request, for the user."""

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> Any:
        if tool_choice not in (None, "auto"):
            raise ValueError("the analyst lets the model choose its tools: tool choice is auto")
        return super().bind_tools(tools, tool_choice="auto", **kwargs)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        try:
            result = super()._generate(messages, stop, run_manager, **kwargs)
        except ResponseRefused as error:
            raise self._failed(str(error)) from None
        except aws.ClientError as error:
            raise self._failed(_service_error(error)) from None
        except _NOT_SENT as error:
            raise self._failed(_not_sent(error)) from None
        except aws.BotoCoreError as error:
            raise self._unknown(_transport(error)) from None
        except ValueError as error:
            # LangChain re-raises some service errors as a ValueError with the original
            # error as its cause. Bedrock answered, so the failure is definite.
            if isinstance(error.__cause__, aws.ClientError):
                raise self._failed(_service_error(error.__cause__)) from None
            raise
        message = result.generations[0].message
        assert isinstance(message, AIMessage)
        return ChatResult(generations=[ChatGeneration(message=_plain(message, self))])

    def _failed(self, problem: str) -> ModelError:
        self.problem = f"{problem} It was not retried and is not sent again; it stays counted."
        return ModelError(self.problem)

    def _unknown(self, problem: str) -> OutcomeUnknown:
        self.problem = (
            f"{problem} Bedrock may have received the request, so it stays counted as one "
            "whose outcome is unknown and is never sent again."
        )
        return OutcomeUnknown(self.problem)


def _plain(message: AIMessage, model: BedrockChatModel) -> AIMessage:
    """The response with only what the graph and the session keep: its content, calls,
    usage and stop reason. HTTP headers and other metadata are dropped."""
    stop = message.response_metadata.get("stopReason")
    return AIMessage(
        content=message.content,
        tool_calls=message.tool_calls,
        invalid_tool_calls=message.invalid_tool_calls,
        usage_metadata=message.usage_metadata,
        response_metadata={
            "stopReason": stop if isinstance(stop, str) else None,
            "model_provider": "bedrock_converse",
            "model_name": model.base_model_id or model.model_id,
        },
    )


# --- Responses -----------------------------------------------------------------------------


def _check_body(response_dict: dict[str, Any], **_: Any) -> None:
    """Refuse a raw response body before botocore parses it."""
    body = response_dict.get("body")
    status = response_dict.get("status_code")
    if not isinstance(body, bytes):
        return
    where = f"Bedrock's response (HTTP {status})"
    if len(body) > MAX_RESPONSE_BYTES:
        raise ResponseRefused(f"{where} is longer than {MAX_RESPONSE_BYTES} bytes.")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise ResponseRefused(f"{where} is not UTF-8 text.") from None
    if not text.strip() and status is not None and status >= 300:
        return  # an error with no body: botocore reads its code from the headers
    try:
        bounded_json.loads(text, subject="the response", holder="a response")
    except bounded_json.BoundsError as error:
        raise ResponseRefused(f"{where} could not be used: {error}.") from None


def _check_parsed(http_response: Any, parsed: dict[str, Any], **_: Any) -> None:
    """Refuse a parsed response the graph could not keep, before LangChain reads it."""
    if getattr(http_response, "status_code", 200) >= 300:
        return
    problem = _shape_problem(parsed)
    if problem is not None:
        raise ResponseRefused(f"Bedrock's response could not be used: {problem}.")


def _shape_problem(parsed: dict[str, Any]) -> str | None:
    output = parsed.get("output")
    message = output.get("message") if isinstance(output, dict) else None
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return "it holds no assistant message"
    content = message.get("content")
    if not isinstance(content, list):
        return "its message has no content list"
    ids: set[str] = set()
    for block in content:
        if not isinstance(block, dict) or len(block) != 1 or not _BLOCKS.issuperset(block):
            kinds = sorted(block) if isinstance(block, dict) else [type(block).__name__]
            return f"it holds a content block this program does not use ({', '.join(kinds)})"
        problem = _block_problem(block, ids)
        if problem is not None:
            return problem
    if not isinstance(parsed.get("stopReason"), str):
        return "it has no stop reason"
    usage = parsed.get("usage")
    if not isinstance(usage, dict) or not all(
        type(usage.get(name)) is int and usage[name] >= 0
        for name in ("inputTokens", "outputTokens")
    ):
        return "its token usage is missing or not counts"
    problem = bounded_json.value_problem([content, usage, parsed["stopReason"]])
    return None if problem is None else f"it holds {problem}"


def _block_problem(block: dict[str, Any], ids: set[str]) -> str | None:
    if "text" in block:
        return None if isinstance(block["text"], str) else "a text block holds no text"
    if "reasoningContent" in block:
        reasoning = block["reasoningContent"]
        text = reasoning.get("reasoningText") if isinstance(reasoning, dict) else None
        if not isinstance(text, dict) or set(reasoning) != {"reasoningText"}:
            return "it holds reasoning in a form this program does not keep"
        return None if isinstance(text.get("text"), str) else "a reasoning block holds no text"
    use = block["toolUse"]
    if not isinstance(use, dict):
        return "a tool call is not an object"
    identifier, name = use.get("toolUseId"), use.get("name")
    if not isinstance(identifier, str) or not identifier or len(identifier) > 128:
        return "a tool call has no usable id"
    if identifier in ids:
        return "two tool calls share an id"
    ids.add(identifier)
    if not isinstance(name, str) or not name or len(name) > 128:
        return "a tool call has no usable name"
    if not isinstance(use.get("input"), dict):
        return "a tool call's arguments are not an object"
    return None


# --- Failures ------------------------------------------------------------------------------

_NOT_SENT = (
    aws.NoCredentialsError,
    aws.PartialCredentialsError,
    aws.CredentialRetrievalError,
    aws.TokenRetrievalError,
    aws.SSOError,
    aws.ParamValidationError,
    aws.EndpointConnectionError,
    aws.ConnectTimeoutError,
)
"""Failures that happen before a request leaves the machine. EndpointConnectionError and
ConnectTimeoutError mean the connection never opened."""

_HINTS = {
    "AccessDeniedException": (
        "The credentials may not invoke this model or profile, or model access is not "
        "granted in this account and Region."
    ),
    "ResourceNotFoundException": "The model or profile was not found for this account and Region.",
    "ValidationException": (
        "Bedrock found the request invalid; the model may not accept this configuration in "
        "this Region."
    ),
    "ThrottlingException": "Bedrock is limiting requests; wait before asking again.",
    "ServiceQuotaExceededException": "A Bedrock quota for this account is used up.",
    "ModelNotReadyException": "The model is not ready to serve requests yet.",
    "ModelTimeoutException": "The model took too long to process the request.",
    "ModelErrorException": "The model failed while processing the request.",
    "InternalServerException": "Bedrock had an internal error.",
    "ServiceUnavailableException": "Bedrock is unavailable at the moment.",
    "UnrecognizedClientException": "The credentials were not accepted.",
    "InvalidSignatureException": "The credentials were not accepted.",
    "ExpiredTokenException": "The credentials have expired.",
}


def _safe(value: object) -> str:
    text = str(value)
    return text if _TOKEN.fullmatch(text) else "unknown"


def _service_error(error: aws.ClientError) -> str:
    response = getattr(error, "response", {}) or {}
    code = _safe(response.get("Error", {}).get("Code", ""))
    metadata = response.get("ResponseMetadata", {})
    status = _safe(metadata.get("HTTPStatusCode", ""))
    request = _safe(metadata.get("RequestId", ""))
    if isinstance(error, ContextOverflowError):
        # LangChain re-raises a context overflow as a subclass of the service's own error.
        hint = "The conversation no longer fits the model's context window."
    else:
        hint = _HINTS.get(code, "")
    stated = f"Bedrock refused the request: {code} (HTTP {status}), request id {request}."
    return f"{stated} {hint}" if hint else stated


def _not_sent(error: Exception) -> str:
    kind = type(error).__name__
    if isinstance(error, aws.ParamValidationError):
        reason = "the SDK found its parameters invalid"
    elif isinstance(error, aws.EndpointConnectionError | aws.ConnectTimeoutError):
        reason = "no connection to Bedrock could be opened"
    else:
        reason = "no usable AWS credentials were found"
    return f"The request was not sent: {reason} ({kind})."


def _transport(error: Exception) -> str:
    kind = type(error).__name__
    if isinstance(error, aws.ReadTimeoutError):
        return f"Bedrock sent no response within {READ_TIMEOUT_SECONDS} seconds ({kind})."
    return f"The connection to Bedrock failed while the request was out ({kind})."


# --- The choice ----------------------------------------------------------------------------


class BedrockChoice(ModelChoice):
    """A Bedrock model, configured offline. Its client is created by `connect`."""

    hosted = True
    provider = "Amazon Bedrock"

    def __init__(self, config: BedrockConfig) -> None:
        self.config = config
        self._client = _DeferredClient()
        base = config.base
        self.model = BedrockChatModel(
            model=config.model,
            base_model=base.model_id,
            provider=base.provider,
            region_name=config.region,
            client=self._client,
            bedrock_client=_NoControlPlane(),
            max_tokens=config.output_tokens,
            temperature=base.temperature,
            additional_model_request_fields={
                key: dict(value) for key, value in base.request_fields.items()
            },
            disable_streaming=True,
            streaming=False,
            cache=False,
            aws_access_key_id=None,
            aws_secret_access_key=None,
            aws_session_token=None,
            bedrock_api_key=None,
        )
        self.chat = self.model
        self.label = (
            f"Amazon Bedrock, {escape(config.describe())}. Hosted: requests leave this machine."
        )

    @property
    def client(self) -> Any:
        """The runtime client, once connected."""
        return self._client.client

    def details(self) -> list[str]:
        base = self.config.base
        temperature = (
            f"temperature {base.temperature:g}"
            if base.temperature is not None
            else "no temperature"
        )
        return [
            (
                f"Requests: {self.config.output_tokens} output tokens at most, tool choice auto, "
                f"thinking off, {temperature}, no streaming. Each is sent once and never retried; "
                f"a connection may take {CONNECT_TIMEOUT_SECONDS} s to open and a response "
                f"{READ_TIMEOUT_SECONDS} s to arrive."
            ),
            (
                f"The configuration was checked offline against an allowlist verified on "
                f"{VERIFIED_ON}. That does not show that your account may use this model, that "
                f"it is available in {self.config.region}, or where a profile routes requests."
            ),
            "Credentials come from the standard AWS chain and are never printed or stored.",
        ]

    def connect(self) -> None:
        if self._client.client is not None:
            return
        try:
            session = boto3.session.Session(region_name=self.config.region)
            credentials = session.get_credentials()
        except aws.BotoCoreError as error:
            raise ProviderUnavailable(
                f"AWS credentials could not be loaded ({type(error).__name__}). Nothing was sent."
            ) from None
        if credentials is None:
            raise ProviderUnavailable(
                "no AWS credentials were found through the standard chain (environment, "
                "shared configuration, single sign-on, container or instance metadata). "
                "Nothing was sent."
            )
        try:
            client = session.client(
                SERVICE, region_name=self.config.region, config=client_config(self.config.region)
            )
        except aws.BotoCoreError as error:
            raise ProviderUnavailable(
                f"the Bedrock client could not be created ({type(error).__name__}). "
                "Nothing was sent."
            ) from None
        client.meta.events.register(f"before-parse.{_EVENTS}", _check_body)
        client.meta.events.register(f"after-call.{_EVENTS}", _check_parsed)
        self._client.client = client

    def take_problem(self) -> str | None:
        problem, self.model.problem = self.model.problem, None
        return None if problem is None else f"Bedrock: {problem}"
