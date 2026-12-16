"""The one way an agent reaches a model: `ctx.llm.complete(LLMRequest) -> LLMResult`.

`ppa.llm.provider.LLMClient` is the implementation: it validates the reply against the request's schema, retries
up to twice with the validator's message, and writes every exchange verbatim (prompt, schema, raw reply or error)
before parsing. The runner hands agents a `LazyLLM`, which builds that client on first use. Anything else given
to an agent as `ctx.llm` must keep those guarantees.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ppa.llm.provider import LLMRequest, LLMResult


@runtime_checkable
class ModelPort(Protocol):
    def complete(self, req: "LLMRequest") -> "LLMResult": ...
