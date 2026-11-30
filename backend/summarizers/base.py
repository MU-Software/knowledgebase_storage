from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self, TypeVar

from pydantic import BaseModel

from backend.consts.prompts import bans_han
from backend.models import MIN_BUDGET_TOKENS, MIN_CONTEXT_TOKENS, PROMPT_OVERHEAD_TOKENS
from backend.schemas import LinkVerdict, NoteRelations, SummaryResult
from backend.summarizers import prompt
from backend.summarizers.prompt import CHARS_PER_TOKEN, estimate_tokens, strict

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from backend.schemas import LLMProviderResolved


logger = logging.getLogger(__name__)

MAX_REDUCE_ROUNDS = 5
ANSWER_TOKENS = 20000
ROUND_TOKENS = 8192
ROUND_ANSWER_TOKENS = 4096
OUTPUT_TOKENS = 32000
TOOL_FAILED = "tool failed"
REPEATED = "already shown above; do not repeat"
REPEATED_CLIPPED = "shown above but cut to fit the context; ask for a narrower path or line range instead"
UNREADABLE = "the arguments were not a JSON object; call the tool again with valid JSON arguments"
CLIPPED = "\n… cut to fit the context; ask for a narrower path or line range to see the rest"
SHRINKS = 2
MIN_TOOL_TOKENS = 2000
ROUND_SHARE = 0.5
MIN_RESULT_CHARS = 1000
HAN_RANGES = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
HAN = re.compile(f"[{HAN_RANGES}\U00020000-\U0003ffff]")
R = TypeVar("R", bound=BaseModel)


class OutOfCreditError(RuntimeError):
    pass


def braced(answer: str) -> str | None:
    start, end = answer.find("{"), answer.rfind("}")
    return None if -1 in (start, end) else answer[start : end + 1]


def capped(settings: dict[str, Any], reserved: int) -> dict[str, Any]:
    if settings.get("thinking"):
        return settings
    return settings | {"max_tokens": min(int(settings.get("max_tokens", reserved)), reserved)}


@dataclass
class Toolbox:
    specs: list[dict[str, Any]]
    run: Callable[[str, dict[str, Any]], Awaitable[str]]
    rounds: int = 6


def used_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(
        max(estimate_tokens(f"{message.get('content') or ''}{json.dumps(message.get('tool_calls') or [])}"), message.get("tokens") or 0)
        for message in messages
    )


@dataclass
class Lookups:
    tools: Toolbox
    budget: int
    seen: dict[str, dict[str, Any]] = field(default_factory=dict)

    async def answer(self, calls: list[dict[str, Any]], parsed: list[dict[str, Any] | None], messages: list[dict[str, Any]]) -> None:
        answers: list[tuple[dict[str, Any], str, str, str]] = []
        for call, arguments in zip(calls, parsed, strict=True):
            name = call["function"]["name"]
            key = name + json.dumps(arguments, sort_keys=True)
            if arguments is None:
                answers.append((call, UNREADABLE, key, "note"))
            elif key in self.seen:
                answers.append((call, REPEATED_CLIPPED if self.seen[key]["content"].endswith(CLIPPED) else REPEATED, key, "note"))
            elif any(held == key for _, _, held, kind in answers if kind == "result"):
                answers.append((call, REPEATED_CLIPPED, key, "twin"))
            else:
                result = await self.tools.run(name, arguments)
                logger.info("%s(%s) returned %d chars", name, json.dumps(arguments, ensure_ascii=False)[:120], len(result))
                answers.append((call, result, key, "result"))

        results = [(text, key) for _, text, key, kind in answers if kind == "result"]
        notes = sum(len(text) for _, text, _, kind in answers if kind != "result")
        left = max(int((self.budget - used_tokens(messages) - MIN_TOOL_TOKENS) * CHARS_PER_TOKEN * ROUND_SHARE) - notes, 0)
        shown: dict[str, str] = {}
        for position, (text, key) in enumerate(sorted(results, key=lambda result: len(result[0]))):
            share = left // (len(results) - position)
            shown[key] = text if len(text) <= share else text[:share] + CLIPPED
            left -= min(len(text), share)

        for call, text, key, kind in answers:
            content = text
            if kind == "result" or (kind == "twin" and shown[key].startswith(TOOL_FAILED)):
                content = shown[key]
            elif kind == "twin":
                content = REPEATED_CLIPPED if shown[key].endswith(CLIPPED) else REPEATED
            message = {"role": "tool", "tool_call_id": call.get("id", ""), "content": content}
            messages.append(message)
            if kind == "result" and not text.startswith(TOOL_FAILED):
                self.seen[key] = message


class Summarizer(ABC):
    retries = 2
    reasoning_tokens = 0

    def __init__(self, provider: LLMProviderResolved, language: str) -> None:
        self.model = provider.model
        self.effort = provider.effort
        self.context_tokens = provider.context_tokens
        self.language = language
        self.bans_han = bans_han(language)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    @abstractmethod
    async def close(self) -> None: ...

    async def complete(self, system: str, user: str, *, schema: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> str:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if text := (await self.turn(messages, [], schema, {"max_tokens": ANSWER_TOKENS, **(settings or {})}, last=True))["content"]:
            return text
        reason = "the provider answered with no text"
        raise RuntimeError(reason)

    @abstractmethod
    async def turn(
        self, messages: list[dict[str, Any]], specs: list[dict[str, Any]], schema: dict[str, Any] | None, settings: dict[str, Any], *, last: bool
    ) -> dict[str, Any]: ...

    def overflowed(self, exc: Exception) -> bool:
        del exc
        return False

    def adds_han(self, text: str, source: str) -> bool:
        return self.bans_han and bool(set(HAN.findall(text)) - set(HAN.findall(source)))

    async def answered(
        self, messages: list[dict[str, Any]], specs: list[dict[str, Any]], schema: dict[str, Any] | None, settings: dict[str, Any], *, last: bool
    ) -> dict[str, Any]:
        for _ in range(SHRINKS):
            try:
                return await self.turn(messages, specs, schema, settings, last=last)
            except Exception as exc:
                long = [message for message in messages if message["role"] == "tool" and len(message["content"]) > MIN_RESULT_CHARS]
                if not self.overflowed(exc) or not long:
                    raise
                logger.warning("the server ran out of context; halving the longer tool results")
                for message in long:
                    message["content"] = message["content"][: len(message["content"]) // 2] + CLIPPED
        return await self.turn(messages, specs, schema, settings, last=last)

    async def rounds(self, system: str, user: str, tools: Toolbox, schema: dict[str, Any] | None, settings: dict[str, Any] | None) -> str:
        chosen = capped({"max_tokens": ROUND_TOKENS, **(settings or {})}, ROUND_ANSWER_TOKENS)
        answer = min(chosen["max_tokens"], ROUND_ANSWER_TOKENS)
        budget = self.budget - answer - estimate_tokens(json.dumps(tools.specs))
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        lookups = Lookups(tools, budget)
        for round_number in range(tools.rounds + 1):
            roomy = budget - used_tokens(messages) >= MIN_TOOL_TOKENS
            if round_number == 0 and not roomy:
                logger.warning("the prompt leaves no room for tools, so nothing is looked up")
                return ""
            last = round_number == tools.rounds or not roomy
            if last:
                messages.append({"role": "user", "content": "No more tools. Answer now from what you found."})
            message = await self.answered(messages, tools.specs, schema if last else None, chosen, last=last)
            calls = message.get("tool_calls") or []
            parsed: list[dict[str, Any] | None] = []
            for call in calls:
                raw = call["function"].get("arguments")
                try:
                    arguments = raw if isinstance(raw, dict) else json.loads(raw or "{}")
                except TypeError, json.JSONDecodeError:
                    arguments = None
                parsed.append(arguments if isinstance(arguments, dict) else None)
                call["function"]["arguments"] = json.dumps(parsed[-1] or {}, ensure_ascii=False)
            messages.append({key: value for key, value in message.items() if key in ("role", "content", "tool_calls", "native", "tokens")})
            logger.info("round %d/%d answered with %d tool call(s)", round_number + 1, tools.rounds + 1, len(calls))
            if not calls or last:
                return str(message.get("content") or "").strip()
            await lookups.answer(calls, parsed, messages)
        return ""

    async def explore(self, system: str, user: str, tools: Toolbox, settings: dict[str, Any] | None = None) -> str:
        return await self.rounds(system, user, tools, None, settings)

    async def investigate(self, system: str, user: str, tools: Toolbox, model: type[R], settings: dict[str, Any] | None = None) -> R | None:
        body = braced(await self.rounds(system, user, tools, strict(model.model_json_schema()), settings))
        if body is None:
            return None
        try:
            return model.model_validate_json(body)
        except ValueError:
            return None

    async def speak(self, system: str, user: str, settings: dict[str, Any] | None = None) -> str:
        return await self.complete(system, user, settings=settings)

    async def shaped(self, system: str, user: str, model: type[R], settings: dict[str, Any] | None = None) -> R:
        answer = await self.complete(system, user, schema=strict(model.model_json_schema()), settings=settings)
        return model.model_validate_json(braced(answer) or answer)

    @property
    def budget(self) -> int:
        budget = self.context_tokens - PROMPT_OVERHEAD_TOKENS - self.reasoning_tokens
        if budget < MIN_BUDGET_TOKENS:
            msg = f"context_tokens {self.context_tokens} leaves no room for the prompt; needs at least {MIN_CONTEXT_TOKENS + self.reasoning_tokens}"
            raise ValueError(msg)
        return budget

    async def fold(self, messages: list[dict[str, Any]], recipe: prompt.Recipe, settings: dict[str, Any] | None = None) -> SummaryResult:
        budget = self.budget
        chunks = prompt.chunk_transcript(messages, budget)
        instruction = recipe.single
        body = chunks[0] if chunks else ""

        for _ in range(MAX_REDUCE_ROUNDS):
            if len(chunks) <= 1:
                break
            partials = [
                await self.complete(recipe.system, prompt.build_user_prompt(recipe.mapped, chunk, recipe.context), settings=settings)
                for chunk in chunks
            ]
            instruction = recipe.reduced
            body = "\n\n---\n\n".join(partials)
            chunks = prompt.split_text(body, budget)
        else:
            if len(chunks) > 1:
                msg = f"summary did not fit the context budget after repeated reduction ({len(chunks)} chunks left)"
                raise RuntimeError(msg)

        body = chunks[0] if chunks else body
        user = prompt.build_user_prompt(instruction, body, recipe.context)
        return SummaryResult.model_validate_json(await self.complete(recipe.system, user, schema=recipe.schema, settings=settings))

    async def summarize(self, messages: list[dict[str, Any]], *, agent: str, project: str, device: str, background: str = "") -> SummaryResult:
        return await self.fold(messages, prompt.session_recipe(self.language, agent=agent, project=project, device=device, background=background))

    async def summarize_project(self, records: list[dict[str, Any]], *, project: str, stage: dict[str, Any]) -> SummaryResult:
        return await self.fold(records, prompt.overview_recipe(str(stage.get("system", "")), project=project), stage)

    async def merge_memories(self, documents: list[dict[str, Any]], *, project: str, name: str, stage: dict[str, Any]) -> str:
        user = prompt.build_user_prompt(prompt.MEMORY_MERGE_INSTRUCTION, prompt.render_documents(documents), f"project: {project} / file: {name}")
        if prompt.estimate_tokens(user) * 2 > self.budget:
            msg = f"{name} and its counterpart do not fit the context budget of this provider"
            raise ValueError(msg)
        merged = (await self.complete(str(stage.get("system", "")), user, settings=stage)).strip() + "\n"
        if self.adds_han(merged, user):
            msg = f"the merged {name} has Chinese characters that none of its documents has"
            raise ValueError(msg)
        return merged

    async def judge_pair(self, records: list[dict[str, Any]], stage: dict[str, Any]) -> LinkVerdict:
        body = prompt.first_that_fits(prompt.render_documents(records), self.budget)
        return await self.shaped(str(stage.get("system", "")), body, LinkVerdict, stage)

    async def find_relations(self, note: list[dict[str, Any]], *, candidates: list[str], stage: dict[str, Any]) -> NoteRelations:
        body = prompt.first_that_fits(prompt.render_documents(note), self.budget // 2)
        titles = prompt.first_that_fits("\n".join(f"- {title}" for title in candidates), self.budget // 2)
        user = prompt.build_user_prompt(prompt.RELATION_INSTRUCTION, f"{body}\n\n---\n\n{titles}", "")
        answer = await self.complete(str(stage.get("system", "")), user, schema=prompt.RELATIONS_JSON_SCHEMA, settings=stage)
        return NoteRelations.model_validate_json(answer)
