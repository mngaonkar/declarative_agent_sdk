"""
Model entries (AC-MODELS-*, AC-VAULT-*, AC-STORE-15, AC-CATALOG-3): an
endpoint configured once on the board, referred to by agents, written into
each agent's agent.yaml and .env, with its key kept encrypted.
"""

import asyncio
import json
import os
import stat

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from declarative_agent_sdk.agent_board import catalog, model_entries
from declarative_agent_sdk.agent_board.server import ControlPlane
from declarative_agent_sdk.agent_board.vault import Vault, VaultError

AUTH = {"Authorization": "Bearer t0ken"}

AGENT_YAML = """# coder's config
name: coder
agent_framework: lean
provider: openai
model: gpt-4.1
temperature: 0.7
tools: []
"""


class FakeMachines:
    """Each agent's files, in memory, and what was done to them."""

    def __init__(self):
        self.yaml = {}
        self.env = {}
        self.restarts = []

    def install(self, plane, monkeypatch):
        d = plane.driver
        monkeypatch.setattr(d, "read_agent_files", lambda m, p: {
            "yaml": self.yaml[p], "instructions": "be brief"})
        monkeypatch.setattr(d, "write_agent_files", self.write)
        monkeypatch.setattr(d, "set_env_var",
                            lambda m, p, name, value, timeout=60: self.env.setdefault(p, {})
                            .__setitem__(name, value))
        monkeypatch.setattr(d, "env_names", lambda m, p: list(self.env.get(p, {})))
        monkeypatch.setattr(d, "supervisor_action", self.action)

    def write(self, machine, prefix, text, instructions):
        if text is not None:
            self.yaml[prefix] = text
        return {"written": ["agent.yaml"] if text is not None else []}

    def action(self, machine, prefix, name, action):
        self.restarts.append(name)
        return {"ok": True, "output": ""}


@pytest.fixture
def board(tmp_path, monkeypatch):
    plane = ControlPlane(db_path=str(tmp_path / "board.db"), token="t0ken")
    fake = FakeMachines()
    fake.install(plane, monkeypatch)
    machine = plane.store.add_machine("box", "localhost", is_local=True)
    agents = {}
    for name in ("coder", "scout"):
        prefix = f"/agents/{name}"
        fake.yaml[prefix] = AGENT_YAML.replace("coder", name)
        agents[name] = plane.store.upsert_agent(machine["id"], {
            "name": name, "prefix": prefix, "url": f"http://127.0.0.1:80{len(agents)}/",
            "provider": "openai", "model": "gpt-4.1", "ready": True})
    return plane, TestClient(plane.app), fake, agents


def entry(client, **fields):
    payload = {"name": "gpt", "provider": "openai", "model": "gpt-5.1",
               "options": {"temperature": "0.2"}, **fields}
    reply = client.post("/api/model-entries", json=payload, headers=AUTH)
    assert reply.status_code == 200, reply.text
    return reply.json()["entry"]


class TestVault:
    def test_round_trip_and_the_key_file_is_private(self, tmp_path):
        vault = Vault(tmp_path)
        token = vault.encrypt("sk-secret")
        assert token and "sk-secret" not in token
        assert vault.decrypt(token) == "sk-secret"
        assert stat.S_IMODE(os.stat(tmp_path / "secret.key").st_mode) == 0o600
        assert Vault(tmp_path).decrypt(token) == "sk-secret"      # same key file, new process

    def test_another_key_file_cannot_read_it(self, tmp_path):
        token = Vault(tmp_path / "a").encrypt("sk-secret")
        with pytest.raises(VaultError, match="Models tab"):
            Vault(tmp_path / "b").decrypt(token)

    def test_no_secret_is_no_ciphertext(self, tmp_path):
        assert Vault(tmp_path).encrypt("") == "" and Vault(tmp_path).decrypt("") == ""


class TestChecking:
    def test_a_vllm_entry_needs_its_endpoint(self):
        with pytest.raises(ValueError, match="endpoint"):
            model_entries.clean({"name": "local", "provider": "vllm", "model": "qwen"})

    def test_options_are_typed_and_bounded(self):
        clean = model_entries.clean({"name": "g", "provider": "google", "model": "gemini-2.5-pro",
                                     "options": {"max_tokens": "8192", "temperature": ""}})
        assert clean["options"] == {"max_tokens": 8192}
        with pytest.raises(ValueError, match="temperature"):
            model_entries.clean({"name": "g", "provider": "google", "model": "m",
                                 "options": {"temperature": 5}})

    def test_an_empty_option_removes_it_from_the_agent(self):
        props = model_entries.properties({"provider": "openai", "model": "gpt-5.1",
                                          "endpoint": "", "options": {}})
        assert props["temperature"] == "" and props["endpoint.url"] == ""


class TestEntries:
    def test_the_key_is_stored_encrypted_and_never_returned(self, board):
        plane, client, _, _ = board
        made = entry(client, api_key="sk-live-123")
        assert made["has_key"] and "api_key" not in made
        row = plane.store.model_entry(made["id"])
        assert row["api_key"] and "sk-live-123" not in row["api_key"]
        listed = client.get("/api/model-entries", headers=AUTH).text
        state = client.get("/api/state", headers=AUTH).text
        assert "sk-live-123" not in listed and "sk-live-123" not in state
        assert row["api_key"] not in listed

    def test_a_name_is_unique(self, board):
        _, client, _, _ = board
        entry(client)
        reply = client.post("/api/model-entries", headers=AUTH,
                            json={"name": "gpt", "provider": "openai", "model": "x"})
        assert reply.status_code == 400 and "already exists" in reply.json()["error"]

    def test_an_entry_in_use_cannot_be_deleted(self, board):
        plane, client, _, agents = board
        made = entry(client)
        plane.store.set_agent_model(agents["coder"]["id"], made["id"])
        assert client.delete(f"/api/model-entries/{made['id']}", headers=AUTH).status_code == 400
        plane.store.set_agent_model(agents["coder"]["id"], None)
        assert client.delete(f"/api/model-entries/{made['id']}", headers=AUTH).status_code == 200


class TestAgentsOnAnEntry:
    def test_choosing_an_entry_writes_it_and_its_key_and_restarts(self, board):
        plane, client, fake, agents = board
        made = entry(client, api_key="sk-live-123")
        reply = client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                           json={"model_id": made["id"]}).json()
        assert reply["sync"]["ok"] and reply["sync"]["changed"]
        config = yaml.safe_load(fake.yaml["/agents/coder"])
        assert config["model"] == "gpt-5.1" and config["temperature"] == 0.2
        assert fake.yaml["/agents/coder"].startswith("# coder's config")   # header kept
        assert fake.env["/agents/coder"] == {"OPENAI_API_KEY": "sk-live-123"}
        assert fake.restarts == ["coder"]
        assert plane.store.agent(agents["coder"]["id"])["model"] == "gpt-5.1"

    def test_editing_the_entry_updates_every_agent_on_it(self, board):
        plane, client, fake, agents = board
        made = entry(client, api_key="sk-old")
        for name in ("coder", "scout"):
            client.put(f"/api/agents/{agents[name]['id']}/model", headers=AUTH,
                       json={"model_id": made["id"]})
        fake.restarts.clear()
        reply = client.put(f"/api/model-entries/{made['id']}", headers=AUTH, json={
            "name": "gpt", "provider": "vllm", "model": "qwen3",
            "endpoint": "http://10.0.0.147:8000/v1", "api_key": "sk-new"}).json()
        assert sorted(r["agent"] for r in reply["synced"]) == ["coder.box", "scout.box"]
        assert all(r["ok"] and r["changed"] for r in reply["synced"])
        for name in ("coder", "scout"):
            config = yaml.safe_load(fake.yaml[f"/agents/{name}"])
            assert config["provider"] == "vllm" and config["model"] == "qwen3"
            assert config["endpoint"] == {"url": "http://10.0.0.147:8000/v1"}
            assert "temperature" not in config           # the entry no longer sets it
            assert fake.env[f"/agents/{name}"]["OPENAI_API_KEY"] == "sk-new"
        assert sorted(fake.restarts) == ["coder", "scout"]

    def test_an_unchanged_agent_is_not_restarted(self, board):
        _, client, fake, agents = board
        made = entry(client)
        client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                   json={"model_id": made["id"]})
        fake.restarts.clear()
        client.put(f"/api/model-entries/{made['id']}", headers=AUTH, json={
            "name": "renamed", "provider": "openai", "model": "gpt-5.1",
            "options": {"temperature": 0.2}})
        assert fake.restarts == []

    def test_saving_settings_keeps_the_entry_s_values(self, board):
        plane, client, fake, agents = board
        made = entry(client, api_key="sk-live-123")
        client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                   json={"model_id": made["id"]})
        reply = client.put(f"/api/agents/{agents['coder']['id']}/config", headers=AUTH, json={
            "properties": {"model": "something-else", "description": "writes code"},
            "api_key": "sk-typed", "restart": False}).json()
        config = yaml.safe_load(fake.yaml["/agents/coder"])
        assert config["model"] == "gpt-5.1" and config["description"] == "writes code"
        assert fake.env["/agents/coder"]["OPENAI_API_KEY"] == "sk-live-123"
        assert any("model entry 'gpt'" in w for w in reply["warnings"])

    def test_back_to_its_own_settings_leaves_the_files_alone(self, board):
        plane, client, fake, agents = board
        made = entry(client)
        client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                   json={"model_id": made["id"]})
        before = fake.yaml["/agents/coder"]
        client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                   json={"model_id": None})
        assert plane.store.agent(agents["coder"]["id"])["model_id"] is None
        assert fake.yaml["/agents/coder"] == before

    def test_an_entry_without_a_key_warns_when_the_agent_has_none(self, board):
        _, client, _, agents = board
        made = entry(client)
        reply = client.put(f"/api/agents/{agents['coder']['id']}/model", headers=AUTH,
                           json={"model_id": made["id"]}).json()
        assert any("OPENAI_API_KEY" in w for w in reply["warnings"])


class TestImport:
    def test_one_entry_per_distinct_setup_and_agents_linked(self, board):
        plane, client, fake, agents = board
        fake.yaml["/agents/scout"] = fake.yaml["/agents/scout"].replace("gpt-4.1", "gpt-5.1")
        reply = client.post("/api/model-entries/import", headers=AUTH).json()
        assert sorted(reply["created"]) == ["gpt-4.1", "gpt-5.1"]
        entries = {e["name"]: e for e in plane.store.model_entries()}
        assert entries["gpt-4.1"]["options"] == {"temperature": 0.7}
        assert not entries["gpt-4.1"]["api_key"]          # keys stay in the agents' .env
        assert plane.store.agent(agents["coder"]["id"])["model_id"] == entries["gpt-4.1"]["id"]
        assert fake.restarts == []                        # nothing rewritten
        again = client.post("/api/model-entries/import", headers=AUTH).json()
        assert again["created"] == [] and again["linked"] == []


class TestListing:
    def run(self, provider, endpoint, key, handler):
        return asyncio.run(catalog.list_entry_models(
            provider, endpoint, key, transport=httpx.MockTransport(handler)))

    def test_google_is_asked_natively_and_only_chat_models_kept(self):
        seen = {}

        def handler(request):
            seen["key"] = request.headers.get("x-goog-api-key")
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
            ]})
        result = self.run("google", "", "g-key", handler)
        assert result["models"] == ["gemini-2.5-pro"] and seen["key"] == "g-key"

    def test_anthropic_is_asked_natively(self):
        def handler(request):
            assert request.headers["x-api-key"] == "a-key"
            assert request.headers["anthropic-version"]
            return httpx.Response(200, json={"data": [{"id": "claude-opus-5-5"}]})
        assert self.run("anthropic", "", "a-key", handler)["models"] == ["claude-opus-5-5"]

    def test_an_endpoint_is_asked_the_openai_way(self):
        def handler(request):
            assert request.url.path == "/v1/models"
            assert request.headers["authorization"] == "Bearer k"
            return httpx.Response(200, json={"data": [{"id": "qwen3"}]})
        assert self.run("vllm", "http://gpu:8000/v1", "k", handler)["models"] == ["qwen3"]

    def test_a_rejected_key_is_a_result(self):
        result = self.run("anthropic", "", "bad", lambda r: httpx.Response(401))
        assert not result["ok"] and "rejected" in result["error"]


def sse(*events):
    """A streamed (server-sent events) reply."""
    text = "".join(f"data: {json.dumps(e) if not isinstance(e, str) else e}\n\n"
                   for e in events)
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


class TestInference:
    """AC-MODELS-9: one short prompt, each provider called its own way, streamed."""

    def run(self, provider, endpoint, key, model, handler, **kw):
        return asyncio.run(catalog.infer_entry(
            provider, endpoint, key, model, transport=httpx.MockTransport(handler), **kw))

    def test_openai_compatible_endpoint(self):
        def handler(request):
            assert request.url.path == "/v1/chat/completions"
            assert request.headers["authorization"] == "Bearer k"
            body = json.loads(request.content)
            assert body["model"] == "qwen3" and body["messages"][0]["role"] == "user"
            assert body["stream"] and body["stream_options"] == {"include_usage": True}
            return sse({"choices": [{"delta": {"role": "assistant"}}]},
                       {"choices": [{"delta": {"reasoning_content": "hmm"}}]},
                       {"choices": [{"delta": {"content": "I am "}}]},
                       {"choices": [{"delta": {"content": " Qwen3."}}]},
                       {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
                       "[DONE]")
        result = self.run("vllm", "http://gpu:8000/v1", "k", "qwen3", handler)
        assert result["ok"] and result["reply"] == "I am  Qwen3."   # kept as sent
        assert (result["tokens_in"], result["tokens_out"]) == (12, 4)
        assert result["elapsed_ms"] >= 0 and not result["error"]
        assert result["ttft_ms"] is not None and not result["tokens_estimated"]

    def test_google_natively(self):
        def handler(request):
            assert request.url.path == "/v1beta/models/gemini-2.5-pro:streamGenerateContent"
            assert request.url.params["alt"] == "sse"
            assert request.headers["x-goog-api-key"] == "g"
            return sse({"candidates": [{"content": {"parts": [
                            {"text": "thinking…", "thought": True}]}}]},
                       {"candidates": [{"content": {"parts": [{"text": "Gemini."}]}}],
                        "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2,
                                          "thoughtsTokenCount": 5}})
        result = self.run("google", "", "g", "gemini-2.5-pro", handler)
        assert result["ok"] and result["reply"] == "Gemini."
        assert result["tokens_out"] == 7          # thinking is output too
        assert "?" not in result["endpoint"]

    def test_anthropic_natively(self):
        def handler(request):
            assert request.url.path == "/v1/messages"
            assert request.headers["x-api-key"] == "a"
            body = json.loads(request.content)
            assert body["max_tokens"] > 0 and body["stream"]
            return sse({"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
                       {"type": "content_block_delta",
                        "delta": {"type": "thinking_delta", "thinking": "hm"}},
                       {"type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": "Claude."}},
                       {"type": "message_delta", "usage": {"output_tokens": 3}},
                       {"type": "message_stop"})
        result = self.run("anthropic", "", "a", "claude-opus-5-5", handler)
        assert result["ok"] and result["reply"] == "Claude." and result["tokens_in"] == 10
        assert result["tokens_out"] == 3

    def test_ttft_and_speed_are_timed_from_the_stream(self):
        async def handler(request):
            async def body():
                await asyncio.sleep(0.3)                      # the wait for a first token
                yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
                for _ in range(10):
                    await asyncio.sleep(0.02)
                    yield b'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
                yield b"data: [DONE]\n\n"
            return httpx.Response(200, content=body())
        result = self.run("vllm", "http://gpu:8000/v1", "", "m", handler)
        assert result["ok"] and result["reply"] == "a" + "b" * 10
        assert 250 <= result["ttft_ms"] < result["elapsed_ms"]
        # No usage reported: 11 events, counted as tokens and marked estimated.
        assert result["tokens_out"] == 11 and result["tokens_estimated"]
        assert 10 <= result["tokens_per_s"] <= 1000

    def test_a_server_without_stream_options_is_asked_again(self):
        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content))
            if "stream_options" in bodies[-1]:
                return httpx.Response(400, json={"error": {"message": "unknown field"}})
            return sse({"choices": [{"delta": {"content": "ok"}}]}, "[DONE]")
        result = self.run("vllm", "http://old:8000/v1", "", "m", handler)
        assert result["ok"] and result["reply"] == "ok" and len(bodies) == 2
        assert result["tokens_estimated"]

    def test_an_error_inside_the_stream_is_a_result(self):
        result = self.run("anthropic", "", "a", "claude", lambda r: sse(
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
        assert not result["ok"] and "Overloaded" in result["error"]

    def test_the_provider_s_reason_is_the_error(self):
        def handler(request):
            return httpx.Response(404, json={"error": {"message": "The model `gpt-9` does not exist"}})
        result = self.run("openai", "", "k", "gpt-9", handler)
        assert not result["ok"] and result["error"] == "HTTP 404: The model `gpt-9` does not exist"

    def test_unreachable_and_slow_are_results(self):
        def refused(request):
            raise httpx.ConnectError("refused")

        def slow(request):
            raise httpx.ReadTimeout("slow")
        assert "could not reach" in self.run("vllm", "http://gpu:1/v1", "", "m", refused)["error"]
        assert "no answer within 5s" in self.run("vllm", "http://gpu:1/v1", "", "m", slow,
                                                  timeout=5)["error"]

    def test_missing_inputs_are_said_before_calling(self):
        def never(request):
            raise AssertionError("no call expected")
        assert "model ID" in self.run("openai", "", "k", "", never)["error"]
        assert "API key" in self.run("anthropic", "", "", "claude", never)["error"]

    def test_the_route_uses_the_stored_key(self, board, monkeypatch):
        _, client, _, _ = board
        made = entry(client, name="gem", provider="google", model="gemini-2.5-pro",
                     api_key="stored-key")
        seen = {}

        async def fake(provider, endpoint, key, model, timeout=120.0, transport=None,
                       messages=None):
            seen.update(provider=provider, key=key, model=model, timeout=timeout,
                        messages=messages)
            return {"ok": True, "reply": "hi", "elapsed_ms": 5}
        monkeypatch.setattr(catalog, "infer_entry", fake)
        conversation = [{"role": "user", "content": "hello"},
                        {"role": "assistant", "content": "hi"},
                        {"role": "user", "content": "what is 2+2?"}]
        reply = client.post("/api/model-entries/infer", headers=AUTH, json={
            "id": made["id"], "provider": "google", "model": "gemini-2.5-pro",
            "options": {"request_timeout": 2}, "messages": conversation})
        assert reply.status_code == 200 and reply.json()["reply"] == "hi"
        assert seen == {"provider": "google", "key": "stored-key", "model": "gemini-2.5-pro",
                        "timeout": 120.0, "messages": conversation}
        # A longer entry timeout wins, up to 300 s.
        for given, waited in ((200, 200.0), (900, 300.0)):
            client.post("/api/model-entries/infer", headers=AUTH, json={
                "id": made["id"], "provider": "google", "model": "gemini-2.5-pro",
                "options": {"request_timeout": given}, "messages": conversation})
            assert seen["timeout"] == waited

    def test_a_bad_conversation_is_a_400(self, board):
        _, client, _, _ = board
        reply = client.post("/api/model-entries/infer", headers=AUTH, json={
            "provider": "vllm", "endpoint": "http://gpu:8000/v1", "model": "m",
            "messages": [{"role": "user", "content": "hi"},
                         {"role": "assistant", "content": "hello"}]})
        assert reply.status_code == 400 and "end with your message" in reply.text


class TestConversation:
    """AC-MODELS-9: the whole conversation is sent, in each provider's shape."""

    TURNS = [{"role": "user", "content": "My name is Ada."},
             {"role": "assistant", "content": "Hello Ada."},
             {"role": "user", "content": "What is my name?"}]

    def capture(self, provider, endpoint, *events):
        sent = {}

        def handler(request):
            sent.update(json.loads(request.content))
            return sse(*events)
        asyncio.run(catalog.infer_entry(provider, endpoint, "k", "m", messages=self.TURNS,
                                        transport=httpx.MockTransport(handler)))
        return sent

    def test_openai_and_anthropic_get_it_as_is(self):
        sent = self.capture("vllm", "http://gpu:8000/v1",
                            {"choices": [{"delta": {"content": "Ada"}}]})
        assert sent["messages"] == self.TURNS
        sent = self.capture("anthropic", "", {"type": "content_block_delta",
                                              "delta": {"type": "text_delta", "text": "Ada"}})
        assert sent["messages"] == self.TURNS

    def test_google_gets_model_turns(self):
        sent = self.capture("google", "", {"candidates": [{"content": {"parts": [{"text": "Ada"}]}}]})
        assert [c["role"] for c in sent["contents"]] == ["user", "model", "user"]
        assert sent["contents"][1]["parts"] == [{"text": "Hello Ada."}]

    def test_a_long_reply_is_kept_whole(self):
        text = "line one\n\n" + "x" * 3000
        result = asyncio.run(catalog.infer_entry(
            "vllm", "http://gpu:8000/v1", "", "m", messages=self.TURNS,
            transport=httpx.MockTransport(lambda r: sse(
                {"choices": [{"delta": {"content": text}}]}))))
        assert result["reply"] == text

    @pytest.mark.parametrize("raw, reason", [
        ([{"role": "system", "content": "x"}], "role"),
        ([{"role": "user", "content": "  "}], "role"),
        ([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}], "end with"),
        ("hello", "list"),
        ([{"role": "user", "content": "a"}] * 101, "list"),
    ])
    def test_bad_conversations_are_refused(self, raw, reason):
        with pytest.raises(ValueError, match=reason):
            catalog.chat_messages(raw)

    def test_nothing_is_the_default_prompt(self):
        assert catalog.chat_messages(None) == [{"role": "user", "content": catalog.INFER_PROMPT}]
