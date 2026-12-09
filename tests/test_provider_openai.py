"""OpenAI / Azure OpenAI / OpenAI-compatible provider, against a fake HTTP server (no network)."""
import json

import httpx
import pytest
from pydantic import BaseModel

from ppa.llm import provider as P


class Ping(BaseModel):
    ok: bool
    echo: str


def _req(tmp_path, **kw):
    return P.LLMRequest(agent="t", purpose="ping", user_content="hi", schema=Ping, cwd=tmp_path / "llm",
                        system_prompt="sys", **kw)


def _completion(content, finish="stop", refusal=None, model="gpt-test"):
    return {"id": "c1", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content, "refusal": refusal}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48,
                      "prompt_tokens_details": {"cached_tokens": 0}}}


def _provider(monkeypatch, kind, handler, env):
    import openai
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    prov = P.OpenAIProvider(kind)
    client_cls = openai.AzureOpenAI if kind == "azure_openai" else openai.OpenAI
    kwargs = dict(api_key="k", http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)
    if kind == "azure_openai":
        kwargs |= dict(azure_endpoint=env["AZURE_OPENAI_ENDPOINT"], api_version="2024-10-21")
    else:
        kwargs |= dict(base_url=env.get("OPENAI_COMPAT_BASE_URL") or None)
    prov.client = client_cls(**kwargs)
    return prov


def test_openai_compat_round_trip_and_exchange_log(tmp_path, monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_completion('{"ok": true, "echo": "x"}'))

    prov = _provider(monkeypatch, "openai_compat", handler,
                     {"OPENAI_COMPAT_BASE_URL": "http://gw.local/v1", "LLM_MODEL_MAPPING": "gpt-test"})
    res = P.LLMClient(prov).complete(_req(tmp_path))
    assert res.data.ok and res.raw.input_tokens == 40 and res.raw.model == "gpt-test"
    body = seen["body"]
    assert seen["url"] == "http://gw.local/v1/chat/completions"
    assert body["model"] == "gpt-test" and "temperature" not in body
    assert body["max_completion_tokens"] == 16000
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is False
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    ex = json.loads(next((tmp_path / "llm" / "exchanges").glob("*-1.json")).read_text())
    assert ex["prompt"] == body["messages"][1]["content"] and ex["raw_text"] == '{"ok": true, "echo": "x"}'
    assert ex["system_prompt"] == "sys" and ex["provider"] == "openai_compat"


def test_json_object_mode_and_validation_retry(tmp_path, monkeypatch):
    replies = iter(['{"ok": "maybe"}', 'Sure: {"ok": true, "echo": "y"}'])
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_completion(next(replies)))

    prov = _provider(monkeypatch, "openai_compat", handler,
                     {"LLM_MODEL_MAPPING": "local-model", "OPENAI_RESPONSE_FORMAT": "json_object",
                      "OPENAI_TOKEN_PARAM": "max_tokens"})
    res = P.LLMClient(prov).complete(_req(tmp_path))
    assert res.attempts == 2 and res.data.echo == "y"
    assert bodies[0]["response_format"] == {"type": "json_object"} and bodies[0]["max_tokens"] == 16000
    assert "rejected by the validator" in bodies[1]["messages"][1]["content"]
    assert len(list((tmp_path / "llm" / "exchanges").glob("*.json"))) == 2


def test_azure_uses_deployment_per_role(tmp_path, monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=_completion('{"ok": true, "echo": "z"}'))

    prov = _provider(monkeypatch, "azure_openai", handler,
                     {"AZURE_OPENAI_ENDPOINT": "https://gt.openai.azure.com", "AZURE_OPENAI_API_KEY": "k",
                      "AZURE_OPENAI_DEPLOYMENT": "base-dep", "AZURE_OPENAI_DEPLOYMENT_JUDGEMENT": "big-dep"})
    P.LLMClient(prov).complete(_req(tmp_path, role="judgement"))
    assert "/openai/deployments/big-dep/chat/completions" in seen["url"]
    P.LLMClient(prov).complete(_req(tmp_path))
    assert "/openai/deployments/base-dep/chat/completions" in seen["url"]


@pytest.mark.parametrize("reply,exc", [
    (dict(content=None, refusal="I can't help with that."), P.PolicyDenied),
    (dict(content="", finish="content_filter"), P.PolicyDenied),
    (dict(content='{"ok": tr', finish="length"), P.LLMError),
])
def test_refusal_filter_and_truncation(tmp_path, monkeypatch, reply, exc):
    prov = _provider(monkeypatch, "openai_compat", lambda r: httpx.Response(200, json=_completion(**reply)),
                     {"LLM_MODEL_MAPPING": "gpt-test"})
    mock_calls = []
    client = P.LLMClient(prov, on_call=mock_calls.append)
    with pytest.raises(exc):
        client.complete(_req(tmp_path))
    if exc is P.PolicyDenied:
        assert len(mock_calls) == 1                      # never retried
    assert (tmp_path / "llm" / "exchanges").exists()     # failed exchanges are logged too


def test_azure_content_filter_400_is_policy(tmp_path, monkeypatch):
    def handler(request):
        return httpx.Response(400, json={"error": {"code": "content_filter", "message": "filtered"}})

    prov = _provider(monkeypatch, "azure_openai", handler,
                     {"AZURE_OPENAI_ENDPOINT": "https://gt.openai.azure.com", "AZURE_OPENAI_API_KEY": "k",
                      "AZURE_OPENAI_DEPLOYMENT": "d"})
    with pytest.raises(P.PolicyDenied):
        P.LLMClient(prov).complete(_req(tmp_path))


def test_claude_alias_rejected_for_openai(tmp_path, monkeypatch):
    prov = _provider(monkeypatch, "openai_compat", lambda r: httpx.Response(500), {"LLM_MODEL_MAPPING": "sonnet"})
    with pytest.raises(P.LLMError, match="must name a model"):
        P.LLMClient(prov).complete(_req(tmp_path))


def test_factory_builds_openai_providers(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://x.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    assert P.get_provider("azure_openai").name == "azure_openai"
    assert P.get_provider("openai").name == "openai_compat"


def test_exchange_logger_never_breaks_the_call(tmp_path):
    # the logger reads the system prompt file; a missing file must not fail a call that does not need it
    mock = P.MockProvider({"ping": {"ok": True, "echo": "x"}})
    req = P.LLMRequest(agent="t", purpose="ping", user_content="hi", schema=Ping, cwd=tmp_path / "llm",
                       system_prompt_file=tmp_path / "missing.md")
    assert P.LLMClient(mock).complete(req).data.ok
    assert not (tmp_path / "llm" / "exchanges").exists()


def test_azure_without_credentials_is_a_setup_error(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://x.openai.azure.com")
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_AD_TOKEN", raising=False)
    with pytest.raises(P.LLMError, match="AZURE_OPENAI_API_KEY"):
        P.get_provider("azure_openai")
