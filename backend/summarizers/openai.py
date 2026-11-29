from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, BadRequestError, Timeout

from backend.models import REASONING_TOKENS
from backend.summarizers.base import OUTPUT_TOKENS, OutOfCreditError, ProviderDownError, Summarizer

if TYPE_CHECKING:
    from openai.types.responses import Response

    from backend.schemas import LLMProviderResolved

CREDIT_CODES = (
    "credit_balance_exhausted",
    "insufficient_quota",
    "billing_hard_limit_reached",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
)


class OpenAISummarizer(Summarizer):
    reasoning_tokens = REASONING_TOKENS

    def __init__(self, provider: LLMProviderResolved, language: str) -> None:
        super().__init__(provider, language)
        self.client = AsyncOpenAI(api_key=provider.api_key, timeout=Timeout(provider.timeout_seconds, connect=provider.connect_timeout_seconds))

    async def close(self) -> None:
        await self.client.close()

    def overflowed(self, exc: Exception) -> bool:
        return isinstance(exc, BadRequestError) and exc.code == "context_length_exceeded"

    async def ask(self, system: str, items: list[Any], schema: dict[str, Any] | None, max_tokens: int, extra: dict[str, Any]) -> Response:
        if self.effort:
            extra["reasoning"] = {"effort": self.effort}
        if schema is not None:
            extra["text"] = {"format": {"type": "json_schema", "name": "result", "schema": schema, "strict": True}}
        try:
            return await self.client.with_options(max_retries=self.retries).responses.create(
                model=self.model,
                instructions=system,
                input=items,
                max_output_tokens=min(max_tokens + self.reasoning_tokens, OUTPUT_TOKENS),
                store=False,
                **extra,
            )
        except APIConnectionError as exc:
            raise ProviderDownError(str(exc)) from exc
        except APIStatusError as exc:
            if exc.status_code == HTTPStatus.PAYMENT_REQUIRED or exc.code in CREDIT_CODES or exc.type in CREDIT_CODES:
                raise OutOfCreditError(exc.message) from exc
            if exc.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
                raise ProviderDownError(exc.message) from exc
            raise

    async def turn(
        self, messages: list[dict[str, Any]], specs: list[dict[str, Any]], schema: dict[str, Any] | None, settings: dict[str, Any], *, last: bool
    ) -> dict[str, Any]:
        items: list[Any] = []
        for message in messages[1:]:
            if message["role"] == "assistant":
                items.extend(message["native"])
            elif message["role"] == "tool":
                items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
            else:
                items.append({"role": "user", "content": message["content"]})

        extra: dict[str, Any] = {}
        if specs:
            extra["tools"] = [{"type": "function", "strict": False, **spec["function"]} for spec in specs]
            extra["tool_choice"] = "none" if last else "auto"
        response = await self.ask(messages[0]["content"], items, schema, settings["max_tokens"], extra)

        finals = [item for item in response.output if item.type == "message" and item.phase != "commentary"]
        refusals = [part.refusal for item in finals for part in item.content if part.type == "refusal"]
        if response.status != "completed" or refusals:
            reason = f"stopped with {response.incomplete_details.reason if response.incomplete_details else response.status}"
            raise RuntimeError(f"refused: {refusals[0]}" if refusals else reason)
        calls = [
            {"id": item.call_id, "function": {"name": item.name, "arguments": item.arguments}}
            for item in response.output
            if item.type == "function_call"
        ]
        text = "".join(part.text for item in finals for part in item.content if part.type == "output_text")
        tokens = response.usage.output_tokens if response.usage else 0
        return {"role": "assistant", "content": text, "tool_calls": calls, "native": response.output, "tokens": tokens}
