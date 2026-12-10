"""Context-aware Japanese-to-English translation through Claude Code, Claude, or a local LLM server."""

from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Mapping

import httpx


MAX_TRANSLATION_ITEMS = 50
MAX_TRANSLATION_REQUEST_BYTES = 128 * 1024
MAX_TRANSLATION_CONTEXT_BYTES = 32 * 1024

BACKENDS = ("claude-code", "claude", "local")
DEFAULT_CLAUDE_CODE_MODEL = "sonnet"
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
DEFAULT_LOCAL_MODEL = "qwen3:8b"
DEFAULT_LOCAL_URL = "http://127.0.0.1:11434/v1"

SYSTEM_PROMPT = (
    "Translate Japanese podcast transcript passages into natural, faithful English. "
    "Use the episode context to resolve idioms and references. Translate only the "
    "passages, without adding information. Return a JSON object whose \"translations\" "
    "array holds exactly one English string for each passage, in the same order."
)
TRANSLATIONS_SCHEMA = {
    "type": "object",
    "properties": {"translations": {"type": "array", "items": {"type": "string"}}},
    "required": ["translations"],
    "additionalProperties": False,
}
_THINK_BLOCK = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)


def bounded_context(context: str | None) -> str:
    context_bytes = (context or "").encode("utf-8")
    if len(context_bytes) > MAX_TRANSLATION_CONTEXT_BYTES:
        return context_bytes[:MAX_TRANSLATION_CONTEXT_BYTES].decode("utf-8", errors="ignore")
    return context or ""


def translation_request_size(texts: list[str], context: str | None = None) -> int:
    payload = {"context": context or "", "passages": texts}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _parse_translations(content: str, expected: int) -> list[str] | None:
    try:
        translated = json.loads(_THINK_BLOCK.sub("", content))["translations"]
    except (KeyError, TypeError, json.JSONDecodeError):
        return None
    if isinstance(translated, list) and len(translated) == expected and all(
        isinstance(item, str) and item.strip() for item in translated
    ):
        return [item.strip() for item in translated]
    return None


class BatchTranslator:
    """Translate passages in batches, splitting a batch whose output does not line up."""

    name = "Translator"
    method = "custom-ja-en-v1"

    def __call__(self, text: str) -> str:
        if not text.strip():
            return ""
        return self.translate_many([text])[0]

    def translate_many(self, texts: list[str], context: str | None = None) -> list[str]:
        """Translate a batch, requiring one English result per Japanese passage."""
        context = bounded_context(context)
        if len(texts) > MAX_TRANSLATION_ITEMS:
            raise ValueError("A translation request cannot contain more than 50 passages")
        if translation_request_size(texts, context) > MAX_TRANSLATION_REQUEST_BYTES:
            raise ValueError("Japanese passages exceed the translation request size limit")
        return self._translate_batch(texts, context)

    def _translate_batch(self, texts: list[str], context: str) -> list[str]:
        translated = _parse_translations(self._complete(texts, context), len(texts))
        if translated is not None:
            return translated
        if len(texts) == 1:
            raise ValueError(f"{self.name} could not return one non-empty translation for a passage")
        midpoint = len(texts) // 2
        return self._translate_batch(texts[:midpoint], context) + self._translate_batch(
            texts[midpoint:], context
        )

    def _complete(self, texts: list[str], context: str) -> str:
        raise NotImplementedError


class ClaudeTranslator(BatchTranslator):
    """Translate through the Claude API with the official Anthropic SDK."""

    name = "Claude"

    def __init__(self, model: str = DEFAULT_CLAUDE_MODEL, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self.model = model
        self.method = f"claude:{model}:ja-en-v1"

    def _complete(self, texts: list[str], context: str) -> str:
        content = []
        if context:
            # The episode context repeats across an episode's batches, so cache it.
            content.append({
                "type": "text",
                "text": f"Episode context:\n{context}",
                "cache_control": {"type": "ephemeral"},
            })
        content.append({"type": "text", "text": json.dumps({"passages": texts}, ensure_ascii=False)})
        with self._client.beta.messages.stream(
            model=self.model,
            max_tokens=64000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": TRANSLATIONS_SCHEMA},
            },
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
        ) as stream:
            message = stream.get_final_message()
        if message.stop_reason == "refusal":
            raise ValueError("Claude declined to translate this transcript")
        # A truncated reply fails to parse, so the batch is split and retried.
        return "".join(block.text for block in message.content if block.type == "text")


class ClaudeCodeTranslator(BatchTranslator):
    """Translate with headless Claude Code, which runs on a Claude subscription such as Pro."""

    name = "Claude Code"
    # API credentials would make Claude Code bill per token instead of using the subscription.
    _API_CREDENTIALS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

    def __init__(self, model: str = DEFAULT_CLAUDE_CODE_MODEL, command: str | None = None,
                 run=subprocess.run, timeout: float = 900):
        self.command = command or shutil.which("claude")
        if not self.command:
            raise RuntimeError("Claude Code is not installed: the claude command was not found")
        self.model = model
        self.method = f"claude-code:{model}:ja-en-v1"
        self._run = run
        self._timeout = timeout

    def _complete(self, texts: list[str], context: str) -> str:
        environment = {
            key: value for key, value in os.environ.items() if key not in self._API_CREDENTIALS
        }
        with tempfile.TemporaryDirectory(prefix="kikitori-claude-") as workdir:
            try:
                completed = self._run(
                    [
                        self.command, "--print",
                        "--model", self.model,
                        "--safe-mode",
                        "--tools", "",
                        "--no-session-persistence",
                        "--output-format", "json",
                        "--system-prompt", SYSTEM_PROMPT,
                        "--json-schema", json.dumps(TRANSLATIONS_SCHEMA),
                    ],
                    input=json.dumps({"context": context, "passages": texts}, ensure_ascii=False),
                    capture_output=True, text=True, encoding="utf-8",
                    cwd=workdir, env=environment, timeout=self._timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("Claude Code did not finish translating in time") from exc
        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError:
            result = None
        if not isinstance(result, dict) or completed.returncode != 0 or result.get("is_error"):
            detail = (result or {}).get("result") if isinstance(result, dict) else None
            detail = detail or completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(f"Claude Code could not translate: {detail or 'unknown error'}")
        output = result.get("structured_output")
        return json.dumps(output, ensure_ascii=False) if output is not None else result.get("result") or ""


class LocalTranslator(BatchTranslator):
    """Translate through an OpenAI-compatible chat server such as Ollama or llama.cpp."""

    name = "The local translation model"

    def __init__(self, model: str = DEFAULT_LOCAL_MODEL, base_url: str = DEFAULT_LOCAL_URL,
                 client: httpx.Client | None = None):
        self._client = client or httpx.Client(
            trust_env=False, timeout=httpx.Timeout(30, read=900)
        )
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.method = f"local:{model}:ja-en-v1"

    def _complete(self, texts: list[str], context: str) -> str:
        try:
            response = self._client.post(f"{self.base_url}/chat/completions", json={
                "model": self.model,
                "stream": False,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(
                        {"context": context, "passages": texts}, ensure_ascii=False
                    )},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "translations", "strict": True, "schema": TRANSLATIONS_SCHEMA},
                },
            })
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Local translation server at {self.base_url} failed: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError):
            return ""
        return content if isinstance(content, str) else ""


@dataclass(frozen=True)
class TranslationSettings:
    backend: str | None
    model: str | None = None
    base_url: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "TranslationSettings":
        environ = os.environ if environ is None else environ
        backend = environ.get("KIKITORI_TRANSLATOR", "").strip().lower()
        if backend in {"", "none", "off"}:
            return cls(None)
        if backend not in BACKENDS:
            raise ValueError(
                f"KIKITORI_TRANSLATOR must be claude-code, claude, local, or none, not {backend!r}"
            )
        default_model = {
            "claude-code": DEFAULT_CLAUDE_CODE_MODEL,
            "claude": DEFAULT_CLAUDE_MODEL,
            "local": DEFAULT_LOCAL_MODEL,
        }[backend]
        model = environ.get("KIKITORI_TRANSLATION_MODEL", "").strip() or default_model
        base_url = None
        if backend == "local":
            base_url = environ.get("KIKITORI_LOCAL_LLM_URL", "").strip() or DEFAULT_LOCAL_URL
        return cls(backend, model, base_url)

    def create(self) -> BatchTranslator | None:
        if self.backend == "claude-code":
            return ClaudeCodeTranslator(self.model)
        if self.backend == "claude":
            return ClaudeTranslator(self.model)
        if self.backend == "local":
            return LocalTranslator(self.model, self.base_url)
        return None

    def describe(self) -> str:
        if self.backend == "claude-code":
            return f"Claude Code on your Claude subscription ({self.model})"
        if self.backend == "claude":
            return f"Claude API ({self.model})"
        if self.backend == "local":
            return f"local model {self.model} at {self.base_url}"
        return "off; set KIKITORI_TRANSLATOR=claude-code, claude, or local to add English"


def translator_from_env() -> BatchTranslator | None:
    return TranslationSettings.from_env().create()
