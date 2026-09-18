"""DeepSeek LLM client plus helpers for parsing structured model output."""

from __future__ import annotations

import json
import re
from typing import Protocol

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from .config import Settings, get_settings


class ChatModel(Protocol):
    """Anything with a LangChain-style ``invoke(messages) -> message`` method."""

    def invoke(self, messages: list[BaseMessage]): ...


def get_llm(settings: Settings | None = None, *, reasoning: bool = False) -> ChatModel:
    """Return a DeepSeek chat model via its OpenAI-compatible endpoint.

    ``deepseek-chat`` handles code edits; ``deepseek-reasoner`` (R1) is used for
    planning and stack-trace analysis when ``reasoning`` is set.
    """
    from langchain_openai import ChatOpenAI

    s = settings or get_settings()
    if not s.deepseek_api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not set. Copy .env.example to .env and add your key.")
    model = s.deepseek_reasoner_model if reasoning else s.deepseek_model
    kwargs = dict(
        model=model,
        api_key=s.deepseek_api_key,
        base_url=s.deepseek_base_url,
        timeout=s.llm_timeout,
        max_retries=s.llm_max_retries,
    )
    if not reasoning:  # the reasoner ignores/rejects sampling params
        kwargs["temperature"] = s.llm_temperature
    return ChatOpenAI(**kwargs)


def ask(llm: ChatModel, system: str, user: str) -> str:
    response = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
    content = response.content
    if isinstance(content, list):  # some providers return content parts
        content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return content


_FENCE_RE = re.compile(r"```[\w+-]*\n(.*?)```", re.DOTALL)


def extract_code_block(text: str) -> str:
    """Return the largest fenced code block, or the raw text if none exists."""
    blocks = _FENCE_RE.findall(text)
    return max(blocks, key=len) if blocks else text.strip()


def extract_json(text: str):
    """Parse the first JSON object/array in ``text`` (fenced or bare)."""
    for candidate in _FENCE_RE.findall(text) + [text]:
        candidate = candidate.strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
        match = re.search(r"(\{.*\}|\[.*\])", candidate, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
    raise ValueError(f"No JSON found in model output: {text[:300]!r}")
