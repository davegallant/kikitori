import json
from types import SimpleNamespace

import httpx
import pytest

from kikitori.translation import (
    ClaudeCodeTranslator,
    ClaudeTranslator,
    LocalTranslator,
    TranslationSettings,
)


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


def fake_claude(reply, stop_reason="end_turn"):
    """A stand-in Anthropic client; reply maps the request's passages to the text Claude returns."""
    calls = []

    def stream(**kwargs):
        calls.append(kwargs)
        passages = json.loads(kwargs["messages"][0]["content"][-1]["text"])["passages"]
        return FakeStream(SimpleNamespace(
            stop_reason=stop_reason,
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=reply(passages)),
            ],
        ))

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    return client, calls


def test_claude_translator_caches_context_and_preserves_passage_order():
    client, calls = fake_claude(lambda passages: json.dumps({"translations": [
        "People in Japan don’t get fired.", "That is called getting fired.",
    ]}))
    translator = ClaudeTranslator(client=client)

    assert translator.translate_many(
        ["日本には首がない", "首になる"],
        context="The conversation explains that 首 means losing your job.",
    ) == ["People in Japan don’t get fired.", "That is called getting fired."]
    request = calls[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["fallbacks"] == "default"
    assert request["output_config"]["format"]["type"] == "json_schema"
    context_block, passages_block = request["messages"][0]["content"]
    assert "The conversation explains" in context_block["text"]
    assert context_block["cache_control"] == {"type": "ephemeral"}
    assert json.loads(passages_block["text"])["passages"] == ["日本には首がない", "首になる"]
    assert translator.method == "claude:claude-opus-5-5:ja-en-v1"


def test_claude_translator_splits_batches_when_model_omits_a_translation():
    requests = []

    def reply(passages):
        requests.append(passages)
        results = [f"English: {passage}" for passage in passages]
        if len(results) > 1:
            results.pop()
        return json.dumps({"translations": results}, ensure_ascii=False)

    client, _ = fake_claude(reply)
    translator = ClaudeTranslator(client=client)

    assert translator.translate_many(["一", "二", "三", "四"]) == [
        "English: 一", "English: 二", "English: 三", "English: 四"
    ]
    assert requests == [
        ["一", "二", "三", "四"],
        ["一", "二"],
        ["一"],
        ["二"],
        ["三", "四"],
        ["三"],
        ["四"],
    ]


@pytest.mark.parametrize("content", [
    '"Only one translation"',
    '{"translations": ["First", " "]}',
    '{"translations": ["First", 2]}',
    '{"other": ["First", "Second"]}',
])
def test_claude_translator_rejects_unaligned_or_invalid_output(content):
    client, _ = fake_claude(lambda passages: content)

    with pytest.raises(ValueError, match="translation"):
        ClaudeTranslator(client=client).translate_many(["一", "二"])


def test_claude_translator_reports_refusal_without_splitting():
    client, calls = fake_claude(lambda passages: "", stop_reason="refusal")

    with pytest.raises(ValueError, match="declined"):
        ClaudeTranslator(client=client).translate_many(["一", "二"])
    assert len(calls) == 1


def local_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_local_translator_posts_openai_compatible_request_and_strips_thinking():
    requests = []

    def handler(request):
        requests.append(request)
        content = '<think>Consider 首.</think>{"translations": ["Hello.", "It is raining."]}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    translator = LocalTranslator(
        model="qwen3:8b", base_url="http://127.0.0.1:11434/v1/", client=local_client(handler)
    )

    assert translator.translate_many(["こんにちは", "雨です"], context="Weather talk") == [
        "Hello.", "It is raining."
    ]
    assert str(requests[0].url) == "http://127.0.0.1:11434/v1/chat/completions"
    body = json.loads(requests[0].content)
    assert body["model"] == "qwen3:8b"
    assert body["response_format"]["type"] == "json_schema"
    assert json.loads(body["messages"][1]["content"]) == {
        "context": "Weather talk", "passages": ["こんにちは", "雨です"]
    }
    assert translator.method == "local:qwen3:8b:ja-en-v1"


def test_local_translator_reports_unreachable_server():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    translator = LocalTranslator(client=local_client(handler))

    with pytest.raises(RuntimeError, match="127.0.0.1:11434"):
        translator.translate_many(["こんにちは"])


def test_settings_default_to_no_translator():
    settings = TranslationSettings.from_env({})

    assert settings.backend is None
    assert settings.create() is None
    assert "KIKITORI_TRANSLATOR" in settings.describe()


def test_settings_choose_backend_model_and_url():
    claude = TranslationSettings.from_env({"KIKITORI_TRANSLATOR": "Claude"})
    local = TranslationSettings.from_env({
        "KIKITORI_TRANSLATOR": "local",
        "KIKITORI_TRANSLATION_MODEL": "gemma3:12b",
        "KIKITORI_LOCAL_LLM_URL": "http://127.0.0.1:8080/v1",
    })

    assert (claude.backend, claude.model) == ("claude", "claude-opus-5-5")
    assert (local.backend, local.model, local.base_url) == (
        "local", "gemma3:12b", "http://127.0.0.1:8080/v1"
    )
    assert isinstance(local.create(), LocalTranslator)


def test_settings_reject_unknown_backend():
    with pytest.raises(ValueError, match="KIKITORI_TRANSLATOR"):
        TranslationSettings.from_env({"KIKITORI_TRANSLATOR": "chatgpt"})


def fake_claude_code(stdout, returncode=0, stderr=""):
    calls = []

    def run(command, **kwargs):
        calls.append({"command": command, **kwargs})
        payload = stdout(json.loads(kwargs["input"])) if callable(stdout) else stdout
        return SimpleNamespace(returncode=returncode, stdout=payload, stderr=stderr)

    return run, calls


def test_claude_code_translator_uses_subscription_without_tools_or_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
    run, calls = fake_claude_code(lambda request: json.dumps({
        "is_error": False,
        "result": "",
        "structured_output": {"translations": [f"English {p}" for p in request["passages"]]},
    }))
    translator = ClaudeCodeTranslator(command="/bin/claude", run=run)

    assert translator.translate_many(["一", "二"], context="Numbers") == ["English 一", "English 二"]
    call = calls[0]
    command = call["command"]
    assert command[:2] == ["/bin/claude", "--print"]
    assert command[command.index("--model") + 1] == "sonnet"
    assert command[command.index("--tools") + 1] == ""
    assert "--safe-mode" in command and "--no-session-persistence" in command
    assert json.loads(command[command.index("--json-schema") + 1])["required"] == ["translations"]
    assert json.loads(call["input"]) == {"context": "Numbers", "passages": ["一", "二"]}
    assert "ANTHROPIC_API_KEY" not in call["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in call["env"]
    assert translator.method == "claude-code:sonnet:ja-en-v1"


def test_claude_code_translator_reports_errors_such_as_usage_limits():
    run, _ = fake_claude_code(
        json.dumps({"is_error": True, "result": "Claude usage limit reached"}), returncode=1
    )

    with pytest.raises(RuntimeError, match="usage limit"):
        ClaudeCodeTranslator(command="/bin/claude", run=run).translate_many(["一"])


def test_claude_code_translator_requires_the_claude_command(monkeypatch):
    monkeypatch.setattr("kikitori.translation.shutil.which", lambda name: None)

    with pytest.raises(RuntimeError, match="not installed"):
        ClaudeCodeTranslator()


def test_settings_choose_claude_code_with_sonnet_by_default():
    settings = TranslationSettings.from_env({"KIKITORI_TRANSLATOR": "claude-code"})

    assert (settings.backend, settings.model) == ("claude-code", "sonnet")
    assert "subscription" in settings.describe()
