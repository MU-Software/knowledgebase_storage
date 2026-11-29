from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

from anthropic import APIConnectionError, APIStatusError, AsyncAnthropic, Timeout

from backend.models import REASONING_TOKENS
from backend.summarizers.base import OUTPUT_TOKENS, OutOfCreditError, ProviderDownError, Summarizer

if TYPE_CHECKING:
    from anthropic.types import Message, MessageParam

    from backend.schemas import LLMProviderResolved


class AnthropicSummarizer(Summarizer):
    reasoning_tokens = REASONING_TOKENS

    def __init__(self, provider: LLMProviderResolved, language: str) -> None:
        super().__init__(provider, language)
        self.client = AsyncAnthropic(api_key=provider.api_key, timeout=Timeout(provider.timeout_seconds, connect=provider.connect_timeout_seconds))

    async def close(self) -> None:
        await self.client.close()

    async def ask(self, system: str, messages: list[MessageParam], schema: dict[str, Any] | None, max_tokens: int, extra: dict[str, Any]) -> Message:
        config: dict[str, Any] = {"effort": self.effort} if self.effort else {}
        if schema is not None:
            config["format"] = {"type": "json_schema", "schema": schema}
        if config:
            extra["output_config"] = config
        if system:
            extra["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        try:
            async with self.client.with_options(max_retries=self.retries).messages.stream(
                model=self.model, max_tokens=min(max_tokens + self.reasoning_tokens, OUTPUT_TOKENS), messages=messages, **extra
            ) as stream:
                message = await stream.get_final_message()
        except APIConnectionError as exc:
            raise ProviderDownError(str(exc)) from exc
        except APIStatusError as exc:
            error = exc.body.get("error") if isinstance(exc.body, dict) else None
            details = error.get("details") if isinstance(error, dict) else None
            code = details.get("error_code") if isinstance(details, dict) else None
            if exc.type == "billing_error" or code == "enforced_spend_limit_reached" or "credit balance" in exc.message.lower():
                raise OutOfCreditError(exc.message) from exc
            if exc.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR or exc.type in ("api_error", "overloaded_error"):
                raise ProviderDownError(exc.message) from exc
            raise
        if message.stop_reason in ("refusal", "max_tokens", "model_context_window_exceeded"):
            category = message.stop_details.category if message.stop_details else None
            reason = f"stopped with {message.stop_reason}" + (f" ({category})" if category else "")
            raise RuntimeError(reason)
        return message

    async def turn(
        self, messages: list[dict[str, Any]], specs: list[dict[str, Any]], schema: dict[str, Any] | None, settings: dict[str, Any], *, last: bool
    ) -> dict[str, Any]:
        conversation: list[dict[str, Any]] = []
        for message in messages[1:]:
            if message["role"] == "assistant":
                conversation.append({"role": "assistant", "content": message["native"]})
                continue
            if message["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": message["tool_call_id"]}
                if message["content"]:
                    block["content"] = message["content"]
            else:
                block = {"type": "text", "text": message["content"]}
            if conversation and conversation[-1]["role"] == "user":
                conversation[-1]["content"].append(block)
            else:
                conversation.append({"role": "user", "content": [block]})

        extra: dict[str, Any] = {}
        if specs:
            extra["tools"] = [
                {"name": spec["function"]["name"], "description": spec["function"]["description"], "input_schema": spec["function"]["parameters"]}
                for spec in specs
            ]
            extra["tool_choice"] = {"type": "none" if last else "auto"}
        if specs and not last:
            extra["cache_control"] = {"type": "ephemeral"}
        reply = await self.ask(messages[0]["content"], cast("list[MessageParam]", conversation), schema, settings["max_tokens"], extra)
        calls = [{"id": block.id, "function": {"name": block.name, "arguments": block.input}} for block in reply.content if block.type == "tool_use"]
        text = "".join(block.text for block in reply.content if block.type == "text")
        return {"role": "assistant", "content": text, "tool_calls": calls, "native": reply.content, "tokens": reply.usage.output_tokens}
