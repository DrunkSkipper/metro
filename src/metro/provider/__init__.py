"""Provider layer: the wire format lives here and nowhere else.

`Provider` (`base.py`) is the contract; `BaseProvider` (`base_provider.py`) the generalized class that
implements it over HTTP and SSE; a wire is a specialization of that — `AnthropicProvider`,
`OpenAIProvider` (the user, 2026-12-18: "provider should be a generalized class - with anthropic/openai
specializations").
"""

from metro.provider.anthropic_provider import AnthropicProvider, describe
from metro.provider.base import (
    Provider,
    ProviderError,
    RetryableProviderError,
    StreamInterrupted,
    backoff_delay,
    retry_call,
    wrap_stream_error,
)
from metro.provider.base_provider import Assembler, BaseProvider
from metro.provider.openai_provider import OpenAIProvider

__all__ = [
    "AnthropicProvider",
    "Assembler",
    "BaseProvider",
    "OpenAIProvider",
    "Provider",
    "ProviderError",
    "RetryableProviderError",
    "StreamInterrupted",
    "backoff_delay",
    "describe",
    "retry_call",
    "wrap_stream_error",
]
