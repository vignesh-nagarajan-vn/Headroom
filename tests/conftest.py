import json
import tomllib
from pathlib import Path

import httpx
import pytest

from headroom import config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def example_data() -> dict:
    with (ROOT / "headroom.example.toml").open("rb") as f:
        return tomllib.load(f)


@pytest.fixture
def cfg(tmp_path, example_data) -> config.Config:
    """The example config with every provider on and keys set, rooted in tmp_path."""
    for p in example_data["providers"].values():
        p["enabled"] = True
    example_data["digest"]["allowed_roots"] = [str(tmp_path / "work")]
    (tmp_path / "work").mkdir()
    secrets = {p["key_env"]: "test-key" for p in example_data["providers"].values()}
    secrets["HEADROOM_TOKEN"] = "tok"
    return config.parse(example_data, secrets, tmp_path)


class MockProvider:
    """An OpenAI-compatible endpoint. `script` maps a provider host to a list of responses
    (status, body or text, headers); the last one repeats. Default: echo a short answer."""

    def __init__(self):
        self.calls: list[dict] = []
        self.script: dict[str, list] = {}
        self.reply = lambda body: "ok"

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        host = request.url.host
        self.calls.append({"host": host, "model": body["model"], "body": body,
                           "auth": request.headers.get("authorization")})
        queue = self.script.get(host)
        if queue:
            status, payload, headers = queue[0] if len(queue) == 1 else queue.pop(0)
            if status != 200:
                return httpx.Response(status, json={"error": {"message": str(payload)}},
                                      headers=headers)
            text = payload
        else:
            text, headers = self.reply(body), {}
        prompt = sum(len(str(m["content"])) for m in body["messages"]) // 4
        return httpx.Response(200, headers=headers, json={
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": max(1, len(text) // 4)},
        })

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@pytest.fixture
def mock() -> MockProvider:
    return MockProvider()
