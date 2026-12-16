"""LLM-powered pair labeling for GoldenMatch boost mode."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Context auto-detection ─────────────────────────────────────────────────

_CONTEXT_MAP = {
    frozenset({"name", "email", "phone"}): "contact list",
    frozenset({"name", "email"}): "contact list",
    frozenset({"name", "phone"}): "contact list",
    frozenset({"title", "manufacturer", "price"}): "product catalog",
    frozenset({"title", "manufacturer"}): "product catalog",
    frozenset({"name", "description", "price"}): "product catalog",
    frozenset({"title", "authors", "venue"}): "publication database",
    frozenset({"title", "authors", "year"}): "publication database",
    frozenset({"address", "city", "state"}): "address database",
}


def detect_context(column_types: dict[str, str]) -> str:
    """Detect dataset context from column types for LLM prompt."""
    _type_set = frozenset(column_types.values())
    col_names = frozenset(c.lower() for c in column_types.keys())

    # Try column types first
    for pattern, context in _CONTEXT_MAP.items():
        if pattern <= col_names:
            return context

    # Heuristic from column type values
    types = set(column_types.values())
    if "name" in types and ("email" in types or "phone" in types):
        return "contact list"
    if "description" in types:
        return "product catalog"

    return "dataset"


# ── Prompt building ────────────────────────────────────────────────────────

def build_prompt(
    record_a: dict, record_b: dict, columns: list[str], context: str,
) -> str:
    """Build the LLM prompt for a single pair."""
    lines_a = []
    lines_b = []
    for col in columns:
        val_a = record_a.get(col, "")
        val_b = record_b.get(col, "")
        if val_a is not None:
            lines_a.append(f"  {col}: {val_a}")
        if val_b is not None:
            lines_b.append(f"  {col}: {val_b}")

    return (
        f"You are deduplicating a {context}. Determine if these two records "
        f"refer to the same real-world entity.\n\n"
        f"Record A:\n" + "\n".join(lines_a) + "\n\n"
        "Record B:\n" + "\n".join(lines_b) + "\n\n"
        "Decide whether these two records are the same entity."
    )


# ── Response parsing ──────────────────────────────────────────────────────

def parse_response(text: str) -> bool | None:
    """Parse LLM response to bool. Returns None if ambiguous."""
    cleaned = text.strip().lower().rstrip(".")
    if cleaned.startswith("y"):
        return True
    if cleaned.startswith("n"):
        return False
    return None


# ── Provider detection ────────────────────────────────────────────────────

def detect_provider() -> tuple[str, str] | None:
    """Detect available LLM provider and API key.

    Returns (provider, api_key) or None if no key found.
    Checks env vars first, then settings file.
    """
    # Env vars first
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_key:
        return ("anthropic", anthropic_key)

    openai_key = os.environ.get("OPENAI_API_KEY")
    if openai_key:
        return ("openai", openai_key)

    # Settings file
    try:
        from goldenmatch.config.settings import load_global_settings
        settings = load_global_settings()
        _raw = settings.to_dict().get("defaults", {})
        # Check for llm keys in settings (future extension)
    except Exception:
        pass

    return None


def get_default_model(provider: str) -> str:
    """Get default model for a provider."""
    if provider == "anthropic":
        return "claude-haiku-4-5-20251001"
    return "gpt-4o-mini"


# ── Cost estimation ───────────────────────────────────────────────────────

def estimate_cost(n_pairs: int, provider: str) -> float:
    """Estimate cost in USD for labeling n_pairs."""
    cost_per_pair = 0.001  # ~$0.001 for Haiku/4o-mini
    return n_pairs * cost_per_pair


# ── Single pair labeling ──────────────────────────────────────────────────

_DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"


def _anthropic_client(api_key: str):
    """Build an Anthropic client, guarding against an empty ANTHROPIC_BASE_URL."""
    try:
        import anthropic
    except ImportError:
        raise ImportError(
            "LLM boost requires the anthropic package. "
            "Install with: pip install goldenmatch[llm]"
        )
    base_url = (os.environ.get("ANTHROPIC_BASE_URL") or "").strip() or _DEFAULT_ANTHROPIC_BASE_URL
    return anthropic.Anthropic(api_key=api_key, base_url=base_url)


def _openai_client(api_key: str):
    """Build an OpenAI client, honoring GOLDENMATCH_LLM_BASE_URL / OPENAI_BASE_URL."""
    try:
        import openai
    except ImportError:
        raise ImportError(
            "LLM boost requires the openai package. "
            "Install with: pip install goldenmatch[llm]"
        )
    base_url = (
        (os.environ.get("GOLDENMATCH_LLM_BASE_URL") or "").strip()
        or (os.environ.get("OPENAI_BASE_URL") or "").strip()
        or _DEFAULT_OPENAI_BASE_URL
    )
    return openai.OpenAI(api_key=api_key, base_url=base_url)


def _call_anthropic(prompt: str, api_key: str, model: str) -> str:
    """Call Anthropic API."""
    client = _anthropic_client(api_key)
    response = client.messages.create(
        model=model,
        max_tokens=10,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.content[0].text


def _call_openai(prompt: str, api_key: str, model: str) -> str:
    """Call OpenAI API."""
    client = _openai_client(api_key)
    response = client.chat.completions.create(
        model=model,
        max_tokens=10,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.choices[0].message.content


# A required boolean, asked for as structured output: no free text to parse.
_LABEL_SCHEMA = {
    "type": "object",
    "properties": {"same_entity": {"type": "boolean"}},
    "required": ["same_entity"],
    "additionalProperties": False,
}
_LABEL_SCHEMA_NAME = "record_match"
_NO_TEMPERATURE_PREFIXES = ("o1", "o3", "o4", "gpt-5")


def _same_entity(answer) -> bool | None:
    """The `same_entity` boolean from a structured answer, or None if it is missing."""
    if isinstance(answer, dict) and isinstance(answer.get("same_entity"), bool):
        return answer["same_entity"]
    return None


def _parse_structured_label(content: str | None) -> bool | None:
    """Parse structured JSON `{same_entity: bool}`, falling back to yes/no text.

    Local OpenAI-compatible servers (e.g. llama.cpp / llamafile) may ignore
    `json_schema` and reply with plain `yes`/`no`; falling back only when JSON
    decoding fails preserves compatibility without accepting malformed JSON.
    """
    text = content or ""
    try:
        return _same_entity(json.loads(text))
    except (ValueError, TypeError):
        return parse_response(text)


def _supports_temperature(model: str) -> bool:
    """Whether an OpenAI model accepts `temperature=0` (reasoning models reject it)."""
    name = model.rsplit("/", 1)[-1].lower()
    return not name.startswith(_NO_TEMPERATURE_PREFIXES)


def _label_anthropic(prompt: str, api_key: str, model: str) -> bool | None:
    """Ask Anthropic for the label using native structured JSON output."""
    client = _anthropic_client(api_key)
    # max_tokens caps thinking plus the answer together. Haiku 4.5 (the default)
    # doesn't think unless asked, but Opus 5.5 / Sonnet 5.5 / Fable think by
    # default, and a tight cap ends the reply before the JSON. 1024 leaves room
    # for a short think on a yes/no question. No `effort`: Haiku 4.5 rejects it.
    response = client.messages.create(
        model=model,
        max_tokens=1024,
        output_config={"format": {"type": "json_schema", "schema": _LABEL_SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    )
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason in ("max_tokens", "refusal"):
        logger.warning("Anthropic labeling stopped with stop_reason=%s; no label.", stop_reason)
        return None
    for block in response.content:
        if getattr(block, "type", None) == "text":
            return _parse_structured_label(getattr(block, "text", None))
    return None


def _label_openai(prompt: str, api_key: str, model: str) -> bool | None:
    """Ask OpenAI for the label as a strict JSON-schema response."""
    client = _openai_client(api_key)
    kwargs: dict = {
        "model": model,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": _LABEL_SCHEMA_NAME, "strict": True, "schema": _LABEL_SCHEMA},
        },
    }
    if _supports_temperature(model):
        kwargs["temperature"] = 0
    response = client.chat.completions.create(**kwargs)
    if not response.choices:
        return None
    return _parse_structured_label(response.choices[0].message.content)


def _call_llm_with_retry(
    prompt: str, provider: str, api_key: str, model: str, max_retries: int = 3,
    call_fn=None,
):
    """Call LLM with exponential backoff retry. Free text unless `call_fn` says otherwise."""
    if call_fn is None:
        call_fn = _call_anthropic if provider == "anthropic" else _call_openai

    for attempt in range(max_retries):
        try:
            return call_fn(prompt, api_key, model)
        except ImportError:
            raise
        except Exception as e:
            if attempt == max_retries - 1:
                raise
            wait = 2 ** attempt
            logger.warning("LLM API error (attempt %d/%d): %s. Retrying in %ds.", attempt + 1, max_retries, e, wait)
            time.sleep(wait)
    return ""  # unreachable


def label_pair(
    record_a: dict, record_b: dict, columns: list[str],
    context: str, provider: str, api_key: str, model: str,
) -> bool | None:
    """Ask the LLM if two records are the same entity. None if it gave no usable answer."""
    prompt = build_prompt(record_a, record_b, columns, context)
    call_fn = _label_anthropic if provider == "anthropic" else _label_openai
    return _call_llm_with_retry(prompt, provider, api_key, model, call_fn=call_fn)


# ── Batch labeling ────────────────────────────────────────────────────────

_PARTIAL_LABELS_FILE = ".goldenmatch_labels_partial.json"


def label_pairs(
    pairs: list[tuple[dict, dict]],
    columns: list[str],
    context: str,
    provider: str,
    api_key: str,
    model: str,
    progress_callback=None,
) -> list[bool]:
    """Label multiple pairs. Saves progress for crash recovery."""
    partial_path = Path(_PARTIAL_LABELS_FILE)
    labels: list[bool | None] = []
    start_idx = 0

    # Resume from partial if exists
    if partial_path.exists():
        try:
            saved = json.loads(partial_path.read_text())
            labels = saved.get("labels", [])
            start_idx = len(labels)
            logger.info("Resuming labeling from pair %d/%d", start_idx, len(pairs))
        except Exception:
            pass

    for i in range(start_idx, len(pairs)):
        record_a, record_b = pairs[i]
        result = label_pair(record_a, record_b, columns, context, provider, api_key, model)

        if result is None:
            logger.warning("Ambiguous LLM response for pair %d, skipping.", i)
            labels.append(False)  # conservative default
        else:
            labels.append(result)

        # Save progress every 10 pairs
        if (i + 1) % 10 == 0:
            partial_path.write_text(json.dumps({"labels": labels}))

        if progress_callback:
            progress_callback(i + 1, len(pairs))

    # Cleanup partial file
    if partial_path.exists():
        partial_path.unlink()

    return labels
