"""Optional LLM integration: prompt templates, response parsing, usage ledger.

The study never *requires* an LLM. Every LLM-assisted generator accepts any
object implementing :class:`LlmClient`, so tests use a fake client and
production runs can use :class:`AnthropicClient` (needs ``pip install .[llm]``
and an ``ANTHROPIC_API_KEY``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class LlmError(RuntimeError):
    """Raised when an LLM call or its response is unusable."""


@dataclass(frozen=True)
class LlmResponse:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


class LlmClient(Protocol):
    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> LlmResponse: ...


class AnthropicClient:
    """Thin adapter over the official ``anthropic`` SDK (imported lazily)."""

    def __init__(self, model: str, temperature: float = 0.0):
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LlmError("the 'anthropic' package is required: pip install '.[llm]'") from exc
        self._client = anthropic.Anthropic()
        self.model = model
        self.temperature = temperature

    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> LlmResponse:  # pragma: no cover
        msg = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            temperature=self.temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text = "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")
        return LlmResponse(text, msg.usage.input_tokens, msg.usage.output_tokens)


# --------------------------------------------------------------------------- #
# prompt templates
# --------------------------------------------------------------------------- #

_PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_SECTION = re.compile(r"^\[(SYSTEM|USER)\]\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PromptTemplate:
    """A ``[SYSTEM]`` / ``[USER]`` prompt file with ``{placeholder}`` fields.

    Only ``{lower_snake_case}`` fields are substituted, in a *single pass*, so
    literal JSON/Rust braces in the template and brace characters inside the
    substituted values are never misinterpreted (``str.format`` would choke).
    """

    system: str
    user: str

    @classmethod
    def parse(cls, text: str) -> PromptTemplate:
        parts = _SECTION.split(text)
        # parts = [preamble, 'SYSTEM', body, 'USER', body]
        sections = {parts[i]: parts[i + 1].strip("\n") for i in range(1, len(parts) - 1, 2)}
        if "SYSTEM" not in sections or "USER" not in sections:
            raise LlmError("prompt file must contain [SYSTEM] and [USER] sections")
        return cls(sections["SYSTEM"], sections["USER"])

    @classmethod
    def load(cls, path: str | Path) -> PromptTemplate:
        return cls.parse(Path(path).read_text(encoding="utf-8"))

    def fields(self) -> set[str]:
        return set(_PLACEHOLDER.findall(self.system)) | set(_PLACEHOLDER.findall(self.user))

    def render(self, **values: object) -> tuple[str, str]:
        missing = self.fields() - set(values)
        if missing:
            raise LlmError(f"missing prompt field(s): {sorted(missing)}")

        def sub(text: str) -> str:
            return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), text)

        return sub(self.system), sub(self.user)


_FENCE = re.compile(r"```[ \t]*([A-Za-z0-9_+-]*)[ \t]*\n(.*?)```", re.DOTALL)


def extract_fenced(text: str, language: str) -> str:
    """Return the body of the first ```` ```<language> ```` block."""
    for lang, body in _FENCE.findall(text):
        if lang.lower() == language.lower():
            return body.rstrip("\n") + "\n"
    raise LlmError(f"no ```{language} fenced block in the model response")


# --------------------------------------------------------------------------- #
# usage ledger
# --------------------------------------------------------------------------- #


@dataclass
class LlmUsage:
    utility: str
    purpose: str  # fuzz_grammar | kani_harness | fault_injection
    input_tokens: int
    output_tokens: int


class LlmLedger:
    """Collects LLM token usage so one-time costs can be amortised later."""

    def __init__(self) -> None:
        self.records: list[LlmUsage] = []

    def add(self, utility: str, purpose: str, response: LlmResponse) -> None:
        self.records.append(LlmUsage(utility, purpose, response.input_tokens, response.output_tokens))

    def totals(self, utility: str, purpose: str) -> tuple[int, int]:
        i = o = 0
        for r in self.records:
            if r.utility == utility and r.purpose == purpose:
                i += r.input_tokens
                o += r.output_tokens
        return i, o

    def to_json(self) -> str:
        return json.dumps([r.__dict__ for r in self.records], indent=2)

    @classmethod
    def from_json(cls, text: str) -> LlmLedger:
        ledger = cls()
        for d in json.loads(text):
            ledger.records.append(LlmUsage(**d))
        return ledger

    @classmethod
    def load(cls, path: str | Path) -> LlmLedger:
        p = Path(path)
        return cls.from_json(p.read_text(encoding="utf-8")) if p.exists() else cls()

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.to_json(), encoding="utf-8")


def usage_cost_usd(input_tokens: int, output_tokens: int, input_usd_per_1m: float, output_usd_per_1m: float) -> float:
    """Dollar cost of a token count under per-million-token prices."""
    return input_tokens / 1e6 * input_usd_per_1m + output_tokens / 1e6 * output_usd_per_1m


def render_into(template: PromptTemplate, values: Mapping[str, object]) -> tuple[str, str]:
    """Convenience wrapper accepting a mapping."""
    return template.render(**values)
