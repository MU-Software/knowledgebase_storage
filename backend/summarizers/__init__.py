from __future__ import annotations

from typing import TYPE_CHECKING

from backend.models import ProviderKind
from backend.summarizers.anthropic import AnthropicSummarizer
from backend.summarizers.base import Summarizer
from backend.summarizers.llama import LlamaCppSummarizer
from backend.summarizers.openai import OpenAISummarizer

if TYPE_CHECKING:
    from backend.schemas import LLMProviderResolved

__all__ = ["AnthropicSummarizer", "LlamaCppSummarizer", "OpenAISummarizer", "Summarizer", "build_summarizer"]


def build_summarizer(provider: LLMProviderResolved, language: str) -> Summarizer:
    if provider.kind == ProviderKind.ANTHROPIC:
        return AnthropicSummarizer(provider, language)
    if provider.kind == ProviderKind.OPENAI:
        return OpenAISummarizer(provider, language)
    return LlamaCppSummarizer(provider, language)
