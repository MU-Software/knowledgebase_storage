from backend.summarizers.anthropic import AnthropicSummarizer
from backend.summarizers.base import Summarizer
from backend.summarizers.llama import LlamaCppSummarizer
from backend.summarizers.openai import OpenAISummarizer

__all__ = ["AnthropicSummarizer", "LlamaCppSummarizer", "OpenAISummarizer", "Summarizer", "build_summarizer"]


def build_summarizer(provider: object, language: str) -> Summarizer:
    from backend.models import ProviderKind

    kind = getattr(provider, "kind", None)
    if kind == ProviderKind.ANTHROPIC:
        return AnthropicSummarizer(provider, language)  # type: ignore[arg-type]
    if kind == ProviderKind.OPENAI:
        return OpenAISummarizer(provider, language)  # type: ignore[arg-type]
    return LlamaCppSummarizer(provider, language)  # type: ignore[arg-type]
