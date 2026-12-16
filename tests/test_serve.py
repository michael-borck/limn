"""Web UI API: session lifecycle, save-to-disk, token auth."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from limn.providers import GeneratedImage, ImageProvider, LoraInfo
from limn.serve import create_app
from tests.conftest import PNG_BYTES


class FakeProvider(ImageProvider):
    name = "fake"

    def generate(self, request):
        return [
            GeneratedImage(PNG_BYTES, seed=request.seed)
            for _ in range(request.count)
        ]

    def list_models(self, request):
        return [f"model-from-{request.base_url or 'default'}"]


class ExplodingProvider(ImageProvider):
    name = "boom"

    def generate(self, request):
        from limn.providers import ProviderError

        raise ProviderError("backend on fire")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("limn.core.get_provider", lambda name: FakeProvider())
    app = create_app({"provider": "swarmui"}, out_dir=tmp_path / "saved")
    return TestClient(app)


def test_index_serves_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Limn" in response.text


def test_config_endpoint(client):
    data = client.get("/api/config").json()
    assert data["provider"] == "swarmui"
    assert "gemini" in data["providers"]


def test_config_reports_advanced_support(client):
    advanced = client.get("/api/config").json()["advanced"]
    assert advanced["swarmui"] is True
    # Hosted image APIs don't honor LoRA / cfg / steps / sampler / scheduler.
    assert advanced["openai"] is False
    assert advanced["gemini"] is False


def test_generate_view_delete_lifecycle(client):
    created = client.post(
        "/api/generate", json={"prompt": "a fox", "count": 2, "seed": 9}
    ).json()["images"]
    assert len(created) == 2
    assert created[0]["prompt"] == "a fox"
    assert created[0]["seed"] == 9

    listed = client.get("/api/images").json()["images"]
    assert [item["id"] for item in listed] == [item["id"] for item in created]

    image = client.get(f"/api/images/{created[0]['id']}")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.content == PNG_BYTES

    assert client.delete(f"/api/images/{created[0]['id']}").status_code == 200
    assert client.get(f"/api/images/{created[0]['id']}").status_code == 404
    assert len(client.get("/api/images").json()["images"]) == 1


def test_models_endpoint(client):
    data = client.post("/api/models", json={}).json()
    assert data == {"models": ["model-from-default"], "provider": "swarmui"}
    # Overrides pass through outside demo mode.
    data = client.post(
        "/api/models", json={"base_url": "https://sw.example.org"}
    ).json()
    assert data["models"] == ["model-from-https://sw.example.org"]


def test_generate_validates_input(client):
    assert (
        client.post("/api/generate", json={"prompt": ""}).status_code == 422
    )
    assert (
        client.post(
            "/api/generate", json={"prompt": "x", "size": "huge"}
        ).status_code
        == 400
    )


def test_generate_requires_some_provider(tmp_path, monkeypatch):
    monkeypatch.setattr("limn.core.get_provider", lambda name: FakeProvider())
    app = create_app({}, out_dir=tmp_path)
    client = TestClient(app)
    response = client.post("/api/generate", json={"prompt": "a fox"})
    assert response.status_code == 400
    assert "provider" in response.json()["detail"].lower()


def test_provider_failure_is_502(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "limn.core.get_provider", lambda name: ExplodingProvider()
    )
    app = create_app({"provider": "boom"}, out_dir=tmp_path)
    response = TestClient(app).post("/api/generate", json={"prompt": "a fox"})
    assert response.status_code == 502
    assert "backend on fire" in response.json()["detail"]


def test_save_writes_to_out_dir(client, tmp_path):
    item = client.post("/api/generate", json={"prompt": "A Red Fox!"}).json()[
        "images"
    ][0]
    saved = client.post(f"/api/images/{item['id']}/save", json={}).json()
    path = tmp_path / "saved" / "a-red-fox.png"
    assert saved["path"] == str(path)
    assert path.read_bytes() == PNG_BYTES

    # Saving again never overwrites.
    again = client.post(f"/api/images/{item['id']}/save", json={}).json()
    assert again["path"].endswith("a-red-fox-2.png")


def test_save_sanitizes_filename(client, tmp_path):
    item = client.post("/api/generate", json={"prompt": "fox"}).json()[
        "images"
    ][0]
    saved = client.post(
        f"/api/images/{item['id']}/save",
        json={"filename": "../../evil"},
    ).json()
    assert saved["path"] == str(tmp_path / "saved" / "evil.png")

    bad = client.post(
        f"/api/images/{item['id']}/save", json={"filename": "..."}
    )
    assert bad.status_code == 400


def test_token_gates_everything(tmp_path, monkeypatch):
    monkeypatch.setattr("limn.core.get_provider", lambda name: FakeProvider())
    app = create_app({"provider": "swarmui"}, token="s3cret", out_dir=tmp_path)
    client = TestClient(app)

    assert client.get("/").status_code == 401
    assert client.get("/api/images").status_code == 401
    assert (
        client.post("/api/generate", json={"prompt": "x"}).status_code == 401
    )

    # Query token works and plants a cookie for subsequent calls.
    page = client.get("/?token=s3cret")
    assert page.status_code == 200
    assert client.get("/api/images").status_code == 200

    # Bearer header works too.
    bare = TestClient(create_app({"provider": "swarmui"}, token="s3cret"))
    assert (
        bare.get(
            "/api/images", headers={"Authorization": "Bearer s3cret"}
        ).status_code
        == 200
    )
    assert (
        bare.get(
            "/api/images", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )


class RecordingProvider(ImageProvider):
    name = "swarmui"
    supports_advanced = True

    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        return [GeneratedImage(PNG_BYTES, seed=request.seed)]

    def list_loras(self, request):
        return [LoraInfo(name="pixel-art", trigger_phrase="in pixel art")]


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    provider = RecordingProvider()
    monkeypatch.setattr("limn.core.get_provider", lambda name: provider)
    client = TestClient(create_app({"provider": "swarmui"}, out_dir=tmp_path))
    return client, provider


def test_generate_passes_advanced_params(recorder):
    client, provider = recorder
    response = client.post(
        "/api/generate",
        json={
            "prompt": "a fox",
            "cfg_scale": 4.5,
            "steps": 25,
            "sampler": "euler",
            "scheduler": "normal",
            "loras": ["pixel-art:0.8"],
        },
    )
    assert response.status_code == 200
    request = provider.requests[0]
    assert request.cfg_scale == 4.5
    assert request.steps == 25
    assert request.sampler == "euler"
    assert request.scheduler == "normal"
    assert request.loras == [("pixel-art", 0.8)]


def test_generate_returns_params_for_again(recorder):
    client, _ = recorder
    item = client.post(
        "/api/generate",
        json={"prompt": "a fox", "seed": 7, "cfg_scale": 4.5, "steps": 25},
    ).json()["images"][0]
    assert item["params"]["seed"] == 7
    assert item["params"]["cfg_scale"] == 4.5
    assert item["params"]["steps"] == 25


def test_params_never_include_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr("limn.core.get_provider", lambda name: RecordingProvider())
    app = create_app(
        {"provider": "swarmui", "api_key": "sekret", "base_url": "https://x"},
        out_dir=tmp_path,
    )
    item = TestClient(app).post(
        "/api/generate", json={"prompt": "a fox"}
    ).json()["images"][0]
    assert "api_key" not in item["params"]
    assert "base_url" not in item["params"]


def test_loras_endpoint(recorder):
    client, _ = recorder
    data = client.post("/api/loras", json={}).json()
    assert data["provider"] == "swarmui"
    assert data["loras"] == [
        {
            "name": "pixel-art",
            "trigger_phrase": "in pixel art",
            "description": None,
        }
    ]


PNG_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


def test_config_reports_ref_support(client):
    refs = client.get("/api/config").json()["refs"]
    assert refs["swarmui"] is True
    assert refs["openai"] is False


def test_generate_with_refs_and_again(recorder):
    client, provider = recorder
    body = {"prompt": "a fox", "refs": [PNG_URL], "ref_mode": "plus"}
    response = client.post("/api/generate", json={**body, "ref_weight": 0.3})
    item = response.json()["images"][0]
    request = provider.requests[0]
    assert request.refs == [PNG_BYTES]
    assert (request.ref_mode, request.ref_weight) == ("plus", 0.3)
    assert item["params"]["ref_count"] == 1
    # The uploaded picture itself is never echoed back.
    assert PNG_URL.split(",")[1] not in response.text
    assert PNG_URL.split(",")[1] not in client.get("/api/images").text

    again = {"prompt": "a fox", "refs_from": item["id"]}
    assert client.post("/api/generate", json=again).status_code == 200
    assert provider.requests[1].refs == [PNG_BYTES]

    client.delete(f"/api/images/{item['id']}")
    gone = client.post("/api/generate", json=again)
    assert gone.status_code == 404
    assert len(provider.requests) == 2


def test_generate_rejects_bad_refs(recorder):
    client, provider = recorder
    bad = client.post("/api/generate", json={"prompt": "x", "refs": ["%%%"]})
    assert bad.status_code == 400
    text = "data:text/plain;base64," + base64.b64encode(b"hello").decode()
    assert "not a PNG" in (
        client.post("/api/generate", json={"prompt": "x", "refs": [text]}).json()[
            "detail"
        ]
    )
    assert provider.requests == []
