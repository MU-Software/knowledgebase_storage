from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from httpx import AsyncClient, HTTPStatusError, ReadTimeout, Timeout, TransportError, codes

from backend.summarizers.base import ANSWER_TOKENS, HAN_RANGES, Summarizer, braced

if TYPE_CHECKING:
    from backend.schemas import LLMProviderResolved


logger = logging.getLogger(__name__)

RETRY_SECONDS = (5.0, 20.0)
ERROR_BODY_CHARS = 500
TAIL_CHARS = 300
RESCUE_PRESENCE = 1.5
NO_HAN = '^(?:[^"\\\\\\x00-\\x1F\\x7F' + HAN_RANGES + '\\U00020000-\\U0003FFFF]|\\\\["\\\\/bfnrt]|\\\\u00[0-9a-fA-F]{2})*$'
UNPATTERNED = frozenset({"enum", "const", "pattern", "format"})


def hanless(schema: object) -> object:
    if isinstance(schema, list):
        return [hanless(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    shaped = {key: hanless(value) for key, value in schema.items()}
    if shaped.get("type") == "string" and not UNPATTERNED & shaped.keys():
        shaped["pattern"] = NO_HAN
    return shaped


class LlamaCppSummarizer(Summarizer):
    def __init__(self, provider: LLMProviderResolved, language: str) -> None:
        super().__init__(provider, language)
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        self.client = AsyncClient(
            base_url=provider.base_url or "",
            headers=headers,
            timeout=Timeout(provider.timeout_seconds, connect=provider.connect_timeout_seconds),
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def post(self, payload: dict[str, Any]) -> dict[str, Any]:
        for wait in (*RETRY_SECONDS[: self.retries], None):
            try:
                response = await self.client.post("/chat/completions", json=payload)
            except TransportError as exc:
                if wait is None or isinstance(exc, ReadTimeout):
                    message = f"no answer from {self.client.base_url}: {exc!r}"
                    raise RuntimeError(message) from exc
                logger.warning("the server dropped the request (%r); trying again in %.0fs", exc, wait)
            else:
                if response.status_code < codes.INTERNAL_SERVER_ERROR or wait is None:
                    break
                logger.warning("the server answered %d (%s); trying again in %.0fs", response.status_code, response.text[:200], wait)
            await asyncio.sleep(wait)
        if response.is_error:
            message = f"{response.status_code} from {response.request.url}: {response.text[:ERROR_BODY_CHARS]}"
            raise HTTPStatusError(message, request=response.request, response=response)
        return response.json()

    def answer_of(self, response: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        choice = response["choices"][0]
        if choice.get("finish_reason") == "length":
            tail = (choice["message"].get("content") or "")[-TAIL_CHARS:]
            logger.warning("the answer stopped at max_tokens %d; it ends with %r", payload["max_tokens"], tail)
        return choice

    async def asked(self, payload: dict[str, Any], *, thinking: bool) -> dict[str, Any]:
        choice = self.answer_of(await self.post(payload), payload)
        if choice.get("finish_reason") != "length" or thinking:
            return choice
        logger.warning("asking again with presence_penalty %.1f", RESCUE_PRESENCE)
        rescue = payload | {"presence_penalty": RESCUE_PRESENCE}
        return self.answer_of(await self.post(rescue), rescue)

    def overflowed(self, exc: Exception) -> bool:
        return isinstance(exc, HTTPStatusError) and exc.response.status_code == codes.BAD_REQUEST and "context" in exc.response.text.lower()

    def payload(self, messages: list[dict[str, Any]], settings: dict[str, Any], schema: dict[str, Any] | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": settings.get("temperature", 0.2),
            "max_tokens": settings.get("max_tokens", ANSWER_TOKENS),
            "chat_template_kwargs": {"enable_thinking": bool(settings.get("thinking", False))},
        }
        if schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": hanless(schema) if self.bans_han else schema},
            }
        return payload

    async def turn(
        self, messages: list[dict[str, Any]], specs: list[dict[str, Any]], schema: dict[str, Any] | None, settings: dict[str, Any], *, last: bool
    ) -> dict[str, Any]:
        payload = self.payload(messages, settings, schema)
        if not last:
            payload["tools"] = specs
        return (await self.asked(payload, thinking=bool(settings.get("thinking"))))["message"]

    async def complete(self, system: str, user: str, *, schema: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> str:
        chosen = settings or {}
        payload = self.payload([{"role": "system", "content": system}, {"role": "user", "content": user}], chosen, schema)
        choice = await self.asked(payload, thinking=bool(chosen.get("thinking")))
        if choice.get("finish_reason") == "length" and chosen.get("thinking"):
            return await self.complete(system, user, schema=schema, settings=chosen | {"thinking": False})
        content = choice["message"].get("content") or ""
        if schema is None:
            return content
        if (body := braced(content)) is None:
            message = f"no JSON object found in response: {content[:200]}"
            raise ValueError(message)
        return body
