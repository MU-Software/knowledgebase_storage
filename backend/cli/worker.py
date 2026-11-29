from __future__ import annotations

import asyncio
import logging
import signal
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from socket import gethostname
from typing import TYPE_CHECKING, Any

import typer
from httpx import AsyncClient, Response, codes
from pydantic import ValidationError

from backend.models import JobKind
from backend.schemas import LLMProviderResolved, SessionItem, SessionNote, WorkerConfig
from backend.summarizers import build_summarizer
from backend.summarizers.base import TOOL_FAILED, OutOfCreditError, ProviderDownError, Toolbox
from backend.summarizers.session import MAX_VERIFIED, SessionCheckpoint, SessionPipeline

if TYPE_CHECKING:
    from collections.abc import Coroutine, Generator

    from backend.summarizers.session import Report

logger = logging.getLogger(__name__)

API_TIMEOUT_SECONDS = 60.0
FALLBACK_POLL_SECONDS = 15.0
HEARTBEAT_SECONDS = 300.0
CREDIT_REST_SECONDS = 3600
DOWN_AFTER = 3
DOWN_REST_SECONDS = 300
PROGRESS_TIMEOUT_SECONDS = 10.0
MAX_ERROR_LENGTH = 2000

SlotKey = tuple[str, int]


@dataclass
class ConfigCache:
    config: WorkerConfig | None = None
    etag: str | None = None

    async def load(self, api: AsyncClient) -> WorkerConfig | None:
        headers = {"If-None-Match": self.etag} if self.etag else {}
        response = await api.get("/api/worker-config", headers=headers)
        if response.status_code == codes.NOT_MODIFIED:
            return self.config

        response.raise_for_status()
        body = response.json()
        runnable: list[LLMProviderResolved] = []
        for raw in body.get("providers") or []:
            try:
                runnable.append(LLMProviderResolved.model_validate(raw))
            except ValidationError as exc:
                logger.warning(
                    "skipping provider %s (%s), which this worker cannot run: %s", raw.get("name"), raw.get("kind"), exc.errors()[0]["msg"]
                )
        self.config = WorkerConfig.model_validate({**body, "providers": runnable})
        self.etag = response.headers.get("ETag")
        logger.info("reloaded worker config: %d provider(s)", len(self.config.providers))
        return self.config

    def provider(self, name: str) -> LLMProviderResolved | None:
        return next((provider for provider in self.providers if provider.name == name), None)

    @property
    def providers(self) -> list[LLMProviderResolved]:
        return self.config.providers if self.config else []

    @property
    def poll_interval(self) -> float:
        return self.config.poll_interval_seconds if self.config else FALLBACK_POLL_SECONDS


class ClaimLost(BaseException):
    pass


@dataclass
class Progress:
    api: AsyncClient
    job: dict[str, Any]
    claimed_with: str
    checkpoint: SessionCheckpoint | None = None

    def reporter(self, provider: str) -> Report:
        async def report(progress: str, *, done: bool = False) -> None:
            label = progress if provider == self.claimed_with else f"{progress} via {provider}"
            body: dict[str, Any] = {"progress": label}
            if done and self.checkpoint is not None:
                self.checkpoint.credit(provider)
                body["checkpoint"] = self.checkpoint.saved()
            try:
                response = await self.api.post(
                    f"/api/jobs/{self.job['id']}/progress", params={"token": self.job["claim_token"]}, json=body, timeout=PROGRESS_TIMEOUT_SECONDS
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not report the progress of job %s: %s", self.job["id"], exc)
                return
            if response.status_code == codes.CONFLICT:
                raise ClaimLost(response.text)
            if response.is_error:
                logger.warning("could not report the progress of job %s: %d %s", self.job["id"], response.status_code, response.text[:200])

        return report


@dataclass
class Gate:
    inflight: dict[str, int] = field(default_factory=dict)
    resting: dict[str, float] = field(default_factory=dict)
    downs: dict[str, set[str]] = field(default_factory=dict)
    rests: dict[str, int] = field(default_factory=dict)

    def rest_left(self, name: str) -> float:
        return max(self.resting.get(name, 0.0) - time.monotonic(), 0.0)

    def recovered(self, name: str) -> None:
        self.downs.pop(name, None)
        self.rests.pop(name, None)

    def note(self, name: str, job_id: str, exc: Exception) -> None:
        if isinstance(exc, OutOfCreditError):
            self.rest(name, CREDIT_REST_SECONDS)
            return
        if not isinstance(exc, ProviderDownError):
            self.recovered(name)
            return
        failed = self.downs.setdefault(name, set())
        failed.add(job_id)
        if len(failed) >= DOWN_AFTER:
            self.rests[name] = rests = self.rests.get(name, 0) + 1
            self.rest(name, min(DOWN_REST_SECONDS * 2 ** (rests - 1), CREDIT_REST_SECONDS))

    def rest(self, name: str, wait: int) -> None:
        logger.warning("provider %s rests for %ds", name, wait)
        self.resting[name] = time.monotonic() + wait

    @contextmanager
    def seat(self, provider: LLMProviderResolved) -> Generator[bool]:
        taken = self.inflight.get(provider.name, 0)
        seated = taken < provider.max_concurrency
        if seated:
            self.inflight[provider.name] = taken + 1
        try:
            yield seated
        finally:
            if seated:
                self.inflight[provider.name] -= 1


def partition(providers: list[LLMProviderResolved], job: dict[str, Any], gate: Gate) -> tuple[list[LLMProviderResolved], int | None, int]:
    age = (datetime.now(UTC) - datetime.fromisoformat(job["last_activity_at"])).total_seconds()
    ready = [provider for provider in providers if age >= provider.min_job_age_seconds and not gate.rest_left(provider.name)]
    waits = [int(provider.min_job_age_seconds - age) for provider in providers if age < provider.min_job_age_seconds]
    rests = [int(rest) for provider in providers if (rest := gate.rest_left(provider.name))]
    return ready, min(waits) if waits else None, min(rests, default=0)


def fallback_order(config: WorkerConfig, first: LLMProviderResolved, job: dict[str, Any]) -> list[LLMProviderResolved]:
    order = [first, *(provider for provider in config.providers if provider.name != first.name)]
    if job.get("priority"):
        order = [provider for provider in order if provider.background_jobs]
    if not job.get("refined_at"):
        return order

    previous = next((provider for provider in config.providers if provider.name == job.get("summarizer")), None)
    return [first] if previous is None else [provider for provider in order if provider.priority < previous.priority]


GIT_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "search_changes",
            "description": "Commits whose diff adds or removes lines matching an extended regex, with the files they touched.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}, "since": {"type": "string"}, "until": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": "Commits in a time range with the files each one changed.",
            "parameters": {
                "type": "object",
                "properties": {"since": {"type": "string"}, "until": {"type": "string"}, "path": {"type": "string"}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_show",
            "description": "One commit's message and diff, optionally limited to a path.",
            "parameters": {"type": "object", "properties": {"commit": {"type": "string"}, "path": {"type": "string"}}, "required": ["commit"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Numbered lines of a file. Leave rev out for the newest commit.",
            "parameters": {
                "type": "object",
                "properties": {"rev": {"type": "string"}, "path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search a revision's files with an extended regex.",
            "parameters": {
                "type": "object",
                "properties": {"rev": {"type": "string"}, "pattern": {"type": "string"}, "path": {"type": "string"}},
                "required": ["rev", "pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "worktree_diff",
            "description": "Uncommitted changes the session left behind, optionally one path. Use this when nothing was committed.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_on_file",
            "description": (
                "Run a shell command on one large file kept outside git, as the session left it. Leave path out to list those files. "
                "{file} in script stands for the file; without a script you get its type. The command runs offline and read-only with "
                "sqlite3, duckdb (parquet, csv, json, sqlite and excel), jq, xmllint, rg, grep, sed, awk, head, tail, wc, file, xxd, "
                "strings, readelf, nm, objdump and addr2line for any architecture, pdftotext, pdfinfo, catdoc, mediainfo, "
                "protoc --decode_raw, h5dump, bsdtar, unzip, zcat, xzcat, zstdcat, iconv and python3. "
                "Files it writes are discarded afterwards. The file sits on read-only storage, so open SQLite as "
                "sqlite3 'file:{file}?immutable=1' when a plain open fails. Output stops at 6000 characters, so narrow it with head or grep."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "script": {"type": "string"}},
                "required": [],
            },
        },
    },
]
COMMANDS = {
    "search_changes": "log",
    "git_log": "log",
    "git_show": "show",
    "read_file": "read_file",
    "grep": "grep",
    "worktree_diff": "worktree",
    "run_on_file": "inspect",
}


def git_toolbox(api: AsyncClient, network_id: str) -> Toolbox:
    async def run(name: str, arguments: dict[str, Any]) -> str:
        try:
            start = int(arguments.get("start") or 1)
            body = {
                "network_id": network_id,
                "command": COMMANDS.get(name, "log"),
                "rev": arguments.get("rev") or arguments.get("commit") or "",
                "path": arguments.get("path") or "",
                "pattern": arguments.get("pattern") or "",
                "since": arguments.get("since") or "",
                "until": arguments.get("until") or "",
                "script": arguments.get("script") or "",
                "start": start,
                "end": int(arguments.get("end") or start + 199),
            }
            response = await api.post("/api/git/query", json=body)
            if response.is_error:
                return f"{TOOL_FAILED} with {response.status_code}: {response.text[:500]}"
            return str(response.json().get("output") or "")
        except Exception as exc:  # noqa: BLE001
            return f"{TOOL_FAILED}: {exc}"

    return Toolbox(specs=GIT_SPECS, run=run, rounds=6)


def moment(value: object) -> str:
    try:
        return datetime.fromisoformat(str(value)).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return ""


def background_of(job: dict[str, Any], plan: dict[str, Any]) -> str:
    lines = [f"This session's project: {job['project']}"]
    if window := " to ".join(filter(None, (moment(plan.get("started_at")), moment(plan.get("ended_at"))))):
        lines.append(f"It ran from {window}. Copy a timestamp with its offset when a tool asks for one.")
    parts = ["\n".join(lines)]
    if state := plan.get("repository"):
        parts.append(f"The repository as it stands now:\n{state}")
    if projects := plan.get("projects"):
        parts.append("Other known projects:\n" + "\n".join(projects))
    if context := job.get("context"):
        parts.append(f"Notes from the projects this one sits under:\n{context}")
    return "\n\n".join(parts) + "\n\n---\n\n"


async def produce_session(
    api: AsyncClient, job: dict[str, Any], provider: LLMProviderResolved, language: str, progress: Progress
) -> tuple[str, dict[str, Any]] | None:
    plan = job.get("plan") or {}
    segments = plan.get("segments") or []
    prompts = job.get("prompts") or {}
    if not segments or "session_chunk" not in prompts:
        return None
    network_id = plan.get("network_id")
    tools = git_toolbox(api, str(network_id)) if network_id else None
    verified = plan.get("verify_max_claims")
    if progress.checkpoint is None:
        progress.checkpoint = SessionCheckpoint.resumed(job.get("checkpoint"), segments, prompts)
    checkpoint = progress.checkpoint
    async with build_summarizer(provider, language) as summarizer:
        pipeline = SessionPipeline(summarizer, prompts, tools, MAX_VERIFIED if verified is None else int(verified))
        try:
            note = await pipeline.run(segments, background_of(job, plan), checkpoint.found, progress.reporter(provider.name))
        except Exception:
            checkpoint.credit(provider.name)
            raise
        filed = await pipeline.filed(segments, plan.get("split") or [], plan.get("candidates") or [], plan.get("names") or [], job["project"])
    return "note", {"notes": [note.model_dump(mode="json") for note in shared(note, filed, job["project"])]}


def shared(note: SessionNote, filed: dict[int, str], container: str) -> list[SessionNote]:
    if not filed:
        return [note]
    owners = {number: project for number, project in filed.items() if project}
    grouped: dict[str, list[SessionItem]] = {}
    for item in note.items:
        grouped.setdefault(owners.get(item.number, container), []).append(item)
    if len(grouped) == 1:
        return [note.model_copy(update={"project": next(iter(grouped))})]
    return [note.model_copy(update={"items": items, "project": project}) for project, items in grouped.items()]


async def produce(job: dict[str, Any], provider: LLMProviderResolved, language: str) -> tuple[str, dict[str, Any]]:
    kind, project = job.get("kind"), job["project"]
    records, targets = job.get("transcript") or [], job.get("targets") or []
    stage = (job.get("prompts") or {}).get(str(kind)) or {}

    async with build_summarizer(provider, language) as summarizer:
        if kind == JobKind.MEMORY_MERGE:
            name = PurePosixPath(job.get("note_path") or "memory.md").name
            return "memory", {"content": await summarizer.merge_memories(records, project=project, name=name, stage=stage)}
        if kind == JobKind.PROJECT_OVERVIEW:
            return "overview", (await summarizer.summarize_project(records, project=project, stage=stage)).model_dump(mode="json")
        if kind == JobKind.PROJECT_LINK:
            return "link", (await summarizer.judge_pair(records, stage)).model_dump(mode="json")
        if kind == JobKind.NOTE_RELATIONS:
            return "relations", (await summarizer.find_relations(records, candidates=targets, stage=stage)).model_dump(mode="json")

        result = await summarizer.summarize(
            records,
            agent=job["agent"],
            project=project,
            device=job["device"],
            background=job.get("context", ""),
        )
    return "result", result.model_dump(mode="json")


async def release(api: AsyncClient, job_id: str, token: str, retry_after: int) -> None:
    with suppress(Exception):
        await api.post(f"/api/jobs/{job_id}/release", params={"token": token, "retry_after": retry_after})


async def process(api: AsyncClient, job: dict[str, Any], config: WorkerConfig, first: LLMProviderResolved, gate: Gate) -> bool:
    job_id, token = job["id"], job["claim_token"]
    errors: list[str] = []
    busy = failed = False
    progress = Progress(api, job, first.name)

    providers, next_eligible_in, rest = partition(fallback_order(config, first, job), job, gate)
    for provider in providers:
        with gate.seat(provider) as seated:
            if not seated:
                logger.info("provider %s is already at capacity; leaving job %s to it", provider.name, job_id)
                busy = True
                continue

            logger.info("working job %s (%s) with %s (project=%s)", job_id, job.get("kind"), provider.name, job["project"])
            try:
                session = job.get("kind") == JobKind.SESSION
                shaped = await produce_session(api, job, provider, config.document_language, progress) if session else None
                endpoint, body = shaped if shaped is not None else await produce(job, provider, config.document_language)
            except Exception as exc:  # noqa: BLE001
                logger.warning("provider %s failed on job %s: %s", provider.name, job_id, exc)
                errors.append(f"{provider.name}: {exc}")
                gate.note(provider.name, job_id, exc)
                if isinstance(exc, OutOfCreditError):
                    rest = rest or CREDIT_REST_SECONDS
                else:
                    failed = True
                continue
            gate.recovered(provider.name)

        priorities = {known.name: known.priority for known in config.providers}
        credited = progress.checkpoint.credited(provider.name, priorities) if progress.checkpoint else provider.name
        try:
            response = await api.post(
                f"/api/jobs/{job_id}/{endpoint}",
                params={"summarizer": credited, "token": token},
                json=body,
            )
            if response.status_code != codes.CONFLICT:
                response.raise_for_status()
        except Exception:
            logger.exception("failed to submit the result of job %s", job_id)
            return False
        if response.status_code == codes.CONFLICT:
            logger.warning("dropping the result of job %s: %s", job_id, response.text)
        else:
            logger.info("job %s done via %s", job_id, provider.name)
        return True

    if busy or next_eligible_in is not None or not failed:
        wait = next_eligible_in if next_eligible_in is not None else 0 if busy else rest
        logger.info("no provider could finish job %s now (%s); handing it back for %ds", job_id, "; ".join(errors) or "none failed", wait)
        await release(api, job_id, token, wait)
        return False

    with suppress(Exception):
        await api.post(
            f"/api/jobs/{job_id}/fail",
            params={"token": token},
            json={"error": "; ".join(errors)[:MAX_ERROR_LENGTH]},
        )
    return False


async def slot(api: AsyncClient, worker: str, key: SlotKey, cache: ConfigCache, gate: Gate) -> None:
    """One provider claims for itself, so every provider works on its own job at the same time."""
    provider_name, seat = key
    while True:
        config, provider = cache.config, cache.provider(provider_name)
        if config is None or provider is None or seat >= provider.max_concurrency:
            return
        if rest := gate.rest_left(provider.name):
            await asyncio.sleep(min(rest, config.poll_interval_seconds))
            continue

        job: dict[str, Any] | None = None
        try:
            job = await claim(
                api, {"worker": f"{worker}:{provider.name}", "provider": provider.name, "min_age_seconds": provider.min_job_age_seconds}
            )
        except Exception:
            logger.exception("%s failed to claim a job", provider.name)

        if job is None or not await hold(api, job, process(api, job, config, provider, gate)):
            await asyncio.sleep(config.poll_interval_seconds)


def claimed_job(response: Response) -> dict[str, Any] | None:
    response.raise_for_status()
    return None if response.status_code == codes.NO_CONTENT else response.json()


async def claim(api: AsyncClient, params: dict[str, Any]) -> dict[str, Any] | None:
    request = asyncio.ensure_future(api.post("/api/jobs/claim", params=params))
    try:
        return claimed_job(await asyncio.shield(request))
    except asyncio.CancelledError:
        with suppress(Exception):
            if (job := claimed_job(await request)) is not None:
                await release(api, job["id"], job["claim_token"], 0)
        raise


async def hold(api: AsyncClient, job: dict[str, Any], work: Coroutine[Any, Any, bool]) -> bool:
    task = asyncio.create_task(work)
    stopping = surfaced = False
    try:
        while not (await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS))[0]:
            try:
                response = await api.post(f"/api/jobs/{job['id']}/heartbeat", params={"token": job["claim_token"]})
                if response.status_code != codes.CONFLICT:
                    response.raise_for_status()
            except Exception:
                logger.exception("failed to send a heartbeat for job %s", job["id"])
                continue
            if response.status_code == codes.CONFLICT and not task.done():
                logger.warning("abandoning job %s: %s", job["id"], response.text)
                return True
        surfaced = True
        return task.result()
    except ClaimLost as exc:
        logger.warning("job %s was taken back while it was being worked on: %s", job["id"], exc)
        return True
    except asyncio.CancelledError:
        stopping = True
        raise
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
        if not surfaced and not task.cancelled() and (error := task.exception()) is not None:
            logger.error("job %s stopped with an error", job["id"], exc_info=error)
        if stopping:
            logger.info("handing job %s back before stopping", job["id"])
            await release(api, job["id"], job["claim_token"], 0)


async def supervise(api: AsyncClient, worker: str, cache: ConfigCache) -> None:
    """Keep one slot per provider seat alive, following whatever the wiki currently says."""
    slots: dict[SlotKey, asyncio.Task[None]] = {}
    gate = Gate()
    try:
        while True:
            known = cache.config
            try:
                await cache.load(api)
            except Exception:
                logger.exception("failed to reload the worker config")
            if cache.config is not known:
                gate.resting.clear()
                gate.downs.clear()
                gate.rests.clear()

            for key in [key for key, task in slots.items() if task.done()]:
                if (exc := slots.pop(key).exception()) is not None:
                    logger.error("slot %s stopped and will be restarted: %s", key, exc)

            wanted = {(provider.name, seat) for provider in cache.providers for seat in range(provider.max_concurrency)}
            for key in wanted - slots.keys():
                slots[key] = asyncio.create_task(slot(api, worker, key, cache, gate), name=f"{key[0]}#{key[1]}")

            await asyncio.sleep(cache.poll_interval)
    finally:
        for task in slots.values():
            task.cancel()
        await asyncio.gather(*slots.values(), return_exceptions=True)


async def run(api_url: str, api_key: str, name: str) -> None:
    async with AsyncClient(base_url=api_url, headers={"X-API-Key": api_key}, timeout=API_TIMEOUT_SECONDS) as api:
        logger.info("worker %s started, polling %s", name, api_url)
        if (main := asyncio.current_task()) is not None:
            loop = asyncio.get_running_loop()

            def stop() -> None:
                loop.add_signal_handler(signal.SIGTERM, logger.info, "already handing jobs back before stopping")
                main.cancel()

            with suppress(NotImplementedError):
                loop.add_signal_handler(signal.SIGTERM, stop)
        try:
            await supervise(api, name, ConfigCache())
        except asyncio.CancelledError:
            logger.info("worker %s stopped", name)


def worker(
    api_url: str = typer.Option(..., envvar="KBSTORE_API_URL", help="Base URL of the knowledgebase API."),
    api_key: str = typer.Option(..., envvar="KBSTORE_API_KEY", help="The api's WORKER_API_KEY."),
    name: str | None = typer.Option(None, help="Worker name recorded on claimed jobs. Defaults to the hostname."),
    log_level: str = typer.Option("INFO", help="Logging level."),
) -> None:
    logging.basicConfig(level=log_level)
    asyncio.run(run(api_url, api_key, name or gethostname()))
