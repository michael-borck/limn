"""Provider clients against faked HTTP."""

from __future__ import annotations

import base64

import pytest

from limn.core import free_memory
from limn.providers import (
    GenerateRequest,
    ProviderError,
    get_provider,
)
from limn.providers.gemini import GeminiProvider, nearest_aspect_ratio
from limn.providers.openai_compat import OpenAICompatibleProvider, OpenAIProvider
from limn.providers.swarmui import SwarmUIProvider
from tests.conftest import JPEG_BYTES, PNG_BYTES, FakeResponse


@pytest.fixture(autouse=True)
def no_provider_env(monkeypatch):
    """Keep the developer's real keys/servers out of provider tests."""
    for var in (
        "SWARMUI_BASE_URL",
        "SWARMUI_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


# --- factory ---------------------------------------------------------------


def test_factory_aliases():
    assert isinstance(get_provider("swarmui"), SwarmUIProvider)
    assert isinstance(get_provider("dalle"), OpenAIProvider)
    assert isinstance(get_provider("imagen"), GeminiProvider)
    assert isinstance(get_provider("OpenAI-Compatible"), OpenAICompatibleProvider)


def test_factory_unknown():
    with pytest.raises(ProviderError, match="Unknown provider"):
        get_provider("midjourney")


# --- swarmui ----------------------------------------------------------------


def test_swarmui_full_flow(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json or {}))
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        if url.endswith("/API/ListModels"):
            return FakeResponse({"files": []})
        return FakeResponse({"images": ["View/local/a.png", "View/local/b.png"]})

    def fake_get(url, headers=None, timeout=None):
        return FakeResponse(content=PNG_BYTES)

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    monkeypatch.setattr("limn.providers.swarmui.requests.get", fake_get)

    request = GenerateRequest(
        prompt="a fox",
        base_url="https://swarm.example.org/",
        size=(1024, 576),
        count=2,
        seed=42,
        negative="blurry",
        model="juggernautXL_v9",
    )
    images = SwarmUIProvider().generate(request)

    assert len(images) == 2
    assert images[0].data == PNG_BYTES
    gen_payload = calls[-1][1]
    assert gen_payload["prompt"] == "a fox"
    assert gen_payload["images"] == 2
    assert gen_payload["width"] == 1024
    assert gen_payload["height"] == 576
    assert gen_payload["seed"] == 42
    assert gen_payload["negativeprompt"] == "blurry"
    assert gen_payload["model"] == "juggernautXL_v9"


def test_swarmui_list_models(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        assert url.endswith("/API/ListModels")
        assert (json or {}).get("subtype") == "Stable-Diffusion"
        return FakeResponse(
            {
                "folders": [],
                "files": [
                    {"name": "juggernautXL_v9.safetensors"},
                    {"name": "Official/sd_xl_base_1.0.safetensors"},
                    {"name": "weird-model.ckpt"},
                ],
            }
        )

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    request = GenerateRequest(prompt="", base_url="https://s.example.org")
    assert SwarmUIProvider().list_models(request) == [
        "juggernautXL_v9",
        "Official/sd_xl_base_1.0",
        "weird-model",
    ]


def test_swarmui_list_loras(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        assert url.endswith("/API/ListModels")
        assert (json or {}).get("subtype") == "LoRA"
        return FakeResponse(
            {
                "folders": [],
                "files": [
                    {
                        "name": "styles/watercolor-v2.safetensors",
                        "trigger_phrase": "w4t3rc0l0r style",
                        "description": "<p>Soft <b>watercolor</b> washes.</p>",
                        "usage_hint": "best at weight 0.8",
                    },
                    # No metadata on the server -> bare name, Nones.
                    {"name": "pixel-art-xl.safetensors", "trigger_phrase": ""},
                ],
            }
        )

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    request = GenerateRequest(prompt="", base_url="https://s.example.org")
    loras = SwarmUIProvider().list_loras(request)
    assert [lora.name for lora in loras] == [
        "styles/watercolor-v2",
        "pixel-art-xl",
    ]
    assert loras[0].trigger_phrase == "w4t3rc0l0r style"
    assert loras[0].description == "Soft watercolor washes. (best at weight 0.8)"
    assert loras[1].trigger_phrase is None
    assert loras[1].description is None


def test_swarmui_list_loras_surfaces_errors(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse({}, status_code=500)

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    request = GenerateRequest(prompt="", base_url="https://s.example.org")
    with pytest.raises(ProviderError, match="SwarmUI error"):
        SwarmUIProvider().list_loras(request)


@pytest.mark.parametrize(
    "provider", [OpenAIProvider(), OpenAICompatibleProvider(), GeminiProvider()]
)
def test_non_swarmui_list_loras_raises(provider):
    request = GenerateRequest(prompt="", base_url="https://x.example.org", api_key="k")
    with pytest.raises(ProviderError, match="no LoRA support"):
        provider.list_loras(request)


def test_openai_list_models_filters_images(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        assert url == "https://api.openai.com/v1/models"
        return FakeResponse(
            {"data": [{"id": "gpt-4o"}, {"id": "dall-e-3"}, {"id": "gpt-image-1"}]}
        )

    monkeypatch.setattr("limn.providers.openai_compat.requests.get", fake_get)
    request = GenerateRequest(prompt="", api_key="k")
    assert OpenAIProvider().list_models(request) == ["dall-e-3", "gpt-image-1"]


def test_openai_compatible_list_models_unfiltered(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        return FakeResponse({"data": [{"id": "sdxl"}, {"id": "flux-schnell"}]})

    monkeypatch.setattr("limn.providers.openai_compat.requests.get", fake_get)
    request = GenerateRequest(prompt="", base_url="http://localhost:8080/v1")
    assert OpenAICompatibleProvider().list_models(request) == [
        "flux-schnell",
        "sdxl",
    ]


def test_gemini_list_models(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None):
        assert url.endswith("/models")
        return FakeResponse(
            {
                "models": [
                    {"name": "models/gemini-2.5-pro"},
                    {"name": "models/imagen-4.0-fast-generate-001"},
                    {"name": "models/imagen-4.0-ultra-generate-001"},
                ]
            }
        )

    monkeypatch.setattr("limn.providers.gemini.requests.get", fake_get)
    request = GenerateRequest(prompt="", api_key="g")
    assert GeminiProvider().list_models(request) == [
        "imagen-4.0-fast-generate-001",
        "imagen-4.0-ultra-generate-001",
    ]


def test_swarmui_basic_auth(monkeypatch):
    seen: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["headers"] = headers
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        return FakeResponse({"images": ["View/a.png"]})

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.get",
        lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
    )
    request = GenerateRequest(
        prompt="a fox",
        base_url="https://s.example.org",
        username="admin",
        password="secret",
    )
    SwarmUIProvider().generate(request)
    # base64("admin:secret") == "YWRtaW46c2VjcmV0"
    assert seen["headers"]["Authorization"] == "Basic YWRtaW46c2VjcmV0"


def test_swarmui_basic_auth_wins_over_bearer(monkeypatch):
    seen: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["headers"] = headers
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        return FakeResponse({"images": ["View/a.png"]})

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.get",
        lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
    )
    request = GenerateRequest(
        prompt="a fox",
        base_url="https://s.example.org",
        api_key="tok",
        username="admin",
        password="secret",
    )
    SwarmUIProvider().generate(request)
    assert seen["headers"]["Authorization"].startswith("Basic ")


def test_swarmui_bearer_when_only_token(monkeypatch):
    seen: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["headers"] = headers
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        return FakeResponse({"images": ["View/a.png"]})

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.get",
        lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
    )
    request = GenerateRequest(
        prompt="a fox", base_url="https://s.example.org", api_key="tok"
    )
    SwarmUIProvider().generate(request)
    assert seen["headers"]["Authorization"] == "Bearer tok"


def _swarmui_faker(gen_payload: dict, lora_files: list[str] | None = None):
    """A fake requests.post covering session, LoRA listing, and generate."""

    def fake_post(url, json=None, headers=None, timeout=None):
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        if url.endswith("/API/ListModels"):
            files = [{"name": n} for n in (lora_files or [])]
            return FakeResponse({"files": files})
        gen_payload.update(json or {})
        return FakeResponse({"images": ["View/a.png"]})

    return fake_post


def test_swarmui_lora_and_params(monkeypatch):
    payload: dict = {}
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.post",
        _swarmui_faker(
            payload,
            lora_files=["pixel-art-xl.safetensors", "styles/detail.safetensors"],
        ),
    )
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.get",
        lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
    )
    request = GenerateRequest(
        prompt="a fox",
        base_url="https://s.example.org",
        loras=[("pixel-art-xl", 1.0), ("detail", 0.5)],
        cfg_scale=5.0,
        steps=30,
        sampler="euler",
        scheduler="normal",
    )
    SwarmUIProvider().generate(request)
    assert payload["loras"] == "pixel-art-xl,detail"
    assert payload["loraweights"] == "1,0.5"
    assert payload["cfgscale"] == 5.0
    assert payload["steps"] == 30
    assert payload["sampler"] == "euler"
    assert payload["scheduler"] == "normal"


def test_swarmui_unknown_lora_raises(monkeypatch):
    payload: dict = {}
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.post",
        _swarmui_faker(payload, lora_files=["pixel-art-xl.safetensors"]),
    )
    request = GenerateRequest(
        prompt="a fox",
        base_url="https://s.example.org",
        loras=[("does-not-exist", 1.0)],
    )
    with pytest.raises(ProviderError, match="LoRA not found"):
        SwarmUIProvider().generate(request)


def test_swarmui_lora_validation_skipped_when_list_fails(monkeypatch):
    payload: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        if url.endswith("/API/ListModels"):
            return FakeResponse(status_code=500)  # can't enumerate
        payload.update(json or {})
        return FakeResponse({"images": ["View/a.png"]})

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    monkeypatch.setattr(
        "limn.providers.swarmui.requests.get",
        lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
    )
    request = GenerateRequest(
        prompt="a fox", base_url="https://s.example.org", loras=[("anything", 1.0)]
    )
    SwarmUIProvider().generate(request)  # does not raise
    assert payload["loras"] == "anything"


def test_non_swarmui_warns_on_advanced_params():
    provider = OpenAICompatibleProvider()
    labels = [
        label
        for label, value in provider.unsupported(
            GenerateRequest(prompt="x", loras=[("a", 1.0)], cfg_scale=5.0)
        )
        if value is not None
    ]
    assert "--lora" in labels
    assert "--cfg" in labels


def test_swarmui_requires_base_url():
    with pytest.raises(ProviderError, match="base_url"):
        SwarmUIProvider().generate(GenerateRequest(prompt="a fox"))


def test_swarmui_no_images_is_error(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        return FakeResponse({"images": []})

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    request = GenerateRequest(prompt="a fox", base_url="https://s.example.org")
    with pytest.raises(ProviderError, match="no images"):
        SwarmUIProvider().generate(request)


# --- openai / openai-compatible ----------------------------------------------


def test_openai_b64_response(monkeypatch):
    seen: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        seen["headers"] = headers
        b64 = base64.b64encode(PNG_BYTES).decode()
        return FakeResponse({"data": [{"b64_json": b64}]})

    monkeypatch.setattr("limn.providers.openai_compat.requests.post", fake_post)

    request = GenerateRequest(prompt="a fox", api_key="sk-test", size=(1024, 1024))
    images = OpenAIProvider().generate(request)

    assert images[0].data == PNG_BYTES
    assert seen["url"] == "https://api.openai.com/v1/images/generations"
    assert seen["headers"]["Authorization"] == "Bearer sk-test"
    assert seen["json"]["model"] == "gpt-image-1"
    assert seen["json"]["size"] == "1024x1024"


def test_openai_url_response(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse({"data": [{"url": "https://cdn.example.org/i.png"}]})

    def fake_get(url, timeout=None):
        return FakeResponse(content=PNG_BYTES)

    monkeypatch.setattr("limn.providers.openai_compat.requests.post", fake_post)
    monkeypatch.setattr("limn.providers.openai_compat.requests.get", fake_get)

    images = OpenAIProvider().generate(GenerateRequest(prompt="x", api_key="k"))
    assert images[0].data == PNG_BYTES


def test_openai_requires_key():
    with pytest.raises(ProviderError, match="API key"):
        OpenAIProvider().generate(GenerateRequest(prompt="a fox"))


def test_openai_surfaces_api_error(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse(
            {"error": {"message": "billing hard limit"}}, status_code=400
        )

    monkeypatch.setattr("limn.providers.openai_compat.requests.post", fake_post)
    with pytest.raises(ProviderError, match="billing hard limit"):
        OpenAIProvider().generate(GenerateRequest(prompt="x", api_key="k"))


def test_openai_compatible_requires_base_url():
    with pytest.raises(ProviderError, match="base_url"):
        OpenAICompatibleProvider().generate(GenerateRequest(prompt="a fox"))


def test_openai_compatible_no_key_needed(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        assert "Authorization" not in (headers or {})
        b64 = base64.b64encode(PNG_BYTES).decode()
        return FakeResponse({"data": [{"b64_json": b64}]})

    monkeypatch.setattr("limn.providers.openai_compat.requests.post", fake_post)
    request = GenerateRequest(prompt="a fox", base_url="http://localhost:8080/v1")
    images = OpenAICompatibleProvider().generate(request)
    assert images[0].data == PNG_BYTES


# --- gemini -------------------------------------------------------------------


def test_nearest_aspect_ratio():
    assert nearest_aspect_ratio((1024, 1024)) == "1:1"
    assert nearest_aspect_ratio((1920, 1080)) == "16:9"
    assert nearest_aspect_ratio((1080, 1920)) == "9:16"
    assert nearest_aspect_ratio((800, 600)) == "4:3"
    assert nearest_aspect_ratio((600, 800)) == "3:4"


def test_gemini_predict(monkeypatch):
    seen: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        seen["headers"] = headers
        b64 = base64.b64encode(PNG_BYTES).decode()
        return FakeResponse(
            {"predictions": [{"bytesBase64Encoded": b64}]}
        )

    monkeypatch.setattr("limn.providers.gemini.requests.post", fake_post)

    request = GenerateRequest(
        prompt="a fox", api_key="g-key", size=(1920, 1080), count=1
    )
    images = GeminiProvider().generate(request)

    assert images[0].data == PNG_BYTES
    assert seen["url"].endswith("imagen-4.0-fast-generate-001:predict")
    assert seen["headers"]["x-goog-api-key"] == "g-key"
    assert seen["json"]["parameters"] == {"sampleCount": 1, "aspectRatio": "16:9"}
    assert seen["json"]["instances"] == [{"prompt": "a fox"}]


def test_gemini_requires_key():
    with pytest.raises(ProviderError, match="API key"):
        GeminiProvider().generate(GenerateRequest(prompt="a fox"))


def test_gemini_env_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "env-key")

    def fake_post(url, json=None, headers=None, timeout=None):
        assert (headers or {}).get("x-goog-api-key") == "env-key"
        b64 = base64.b64encode(PNG_BYTES).decode()
        return FakeResponse({"predictions": [{"bytesBase64Encoded": b64}]})

    monkeypatch.setattr("limn.providers.gemini.requests.post", fake_post)
    images = GeminiProvider().generate(GenerateRequest(prompt="a fox"))
    assert len(images) == 1


def test_gemini_surfaces_api_error(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse(
            {"error": {"message": "API key not valid"}}, status_code=400
        )

    monkeypatch.setattr("limn.providers.gemini.requests.post", fake_post)
    with pytest.raises(ProviderError, match="API key not valid"):
        GeminiProvider().generate(GenerateRequest(prompt="x", api_key="bad"))


# --- reference images ---------------------------------------------------------

LIGHTNING = "qwen/Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16"
QWEN = "qwen-image-edit-2511-Q4_K_M"
KLEIN = "flux-2-klein-4b"


class FakeSwarm:
    """A SwarmUI that knows some models and LoRAs, recording what it's asked."""

    def __init__(self, monkeypatch, models=None, loras=(LIGHTNING,)):
        self.models = models or {}
        self.loras = loras
        self.payloads: list[dict] = []
        self.model_lookups = 0
        self.fail_listing = False
        monkeypatch.setattr("limn.providers.swarmui._architectures", {})
        monkeypatch.setattr("limn.providers.swarmui.requests.post", self.post)
        monkeypatch.setattr(
            "limn.providers.swarmui.requests.get",
            lambda url, headers=None, timeout=None: FakeResponse(content=PNG_BYTES),
        )

    def post(self, url, json=None, headers=None, timeout=None):
        json = json or {}
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        if url.endswith("/API/ListModels"):
            if self.fail_listing:
                return FakeResponse(status_code=500)
            if json["subtype"] == "LoRA":
                files = [{"name": f"{n}.safetensors"} for n in self.loras]
                return FakeResponse({"files": files})
            self.model_lookups += 1
            return FakeResponse(
                {
                    "files": [
                        {"name": name, "architecture": arch}
                        for name, arch in self.models.items()
                    ]
                }
            )
        self.payloads.append(json)
        return FakeResponse({"images": ["View/a.png"]})

    def generate(self, model, refs=1, **kwargs) -> dict:
        SwarmUIProvider().generate(
            GenerateRequest(
                prompt="a fox",
                base_url="https://s.example.org",
                model=model,
                refs=[PNG_BYTES] * refs,
                **kwargs,
            )
        )
        return self.payloads[-1]


@pytest.mark.parametrize(
    "arch",
    [
        "stable-diffusion-xl-v0_9-base",
        "stable-diffusion-xl-v1-base",
        "stable-diffusion-v1",
    ],
)
def test_refs_use_ip_adapter_on_sd_models(monkeypatch, capsys, arch):
    swarm = FakeSwarm(monkeypatch, {"sd.safetensors": arch})
    payload = swarm.generate("sd", refs=2)
    url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
    assert payload["promptimages"] == [url, url]
    assert payload["useipadapter"] == "STANDARD (medium strength)"
    assert payload["ipadapterweight"] == 0.5
    assert not {"loras", "steps", "cfgscale"} & payload.keys()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("mode", "preset"),
    [("plus", "PLUS (high strength)"), ("face", "PLUS FACE (portraits)")],
)
def test_ref_mode_and_weight(monkeypatch, mode, preset):
    swarm = FakeSwarm(monkeypatch, {"sd.safetensors": "stable-diffusion-xl-v1-base"})
    payload = swarm.generate("sd", ref_mode=mode, ref_weight=0.0)
    assert payload["useipadapter"] == preset
    assert payload["ipadapterweight"] == 0.0  # an explicit zero is kept


def test_refs_label_jpeg_as_jpeg(monkeypatch):
    swarm = FakeSwarm(monkeypatch, {"sd.safetensors": "stable-diffusion-xl-v1-base"})
    SwarmUIProvider().generate(
        GenerateRequest(
            prompt="x", base_url="https://s", model="sd", refs=[JPEG_BYTES]
        )
    )
    assert swarm.payloads[0]["promptimages"][0].startswith("data:image/jpeg;base64,")


@pytest.mark.parametrize("arch", ["qwen-image-edit-plus", "qwen-image"])
def test_refs_on_qwen_edit_get_lightning_defaults(monkeypatch, arch):
    swarm = FakeSwarm(monkeypatch, {f"{QWEN}.gguf": arch})
    payload = swarm.generate(QWEN, refs=3)
    assert len(payload["promptimages"]) == 3
    assert "useipadapter" not in payload
    assert "ipadapterweight" not in payload
    assert payload["loras"] == LIGHTNING
    assert payload["loraweights"] == "1"
    assert payload["steps"] == 4
    assert payload["cfgscale"] == 1


def test_qwen_edit_keeps_user_settings(monkeypatch):
    swarm = FakeSwarm(
        monkeypatch, {f"{QWEN}.gguf": "qwen-image-edit-plus"}, (LIGHTNING, "style")
    )
    payload = swarm.generate(QWEN, steps=8, cfg_scale=2.5)
    assert payload["loras"] == LIGHTNING
    assert (payload["steps"], payload["cfgscale"]) == (8, 2.5)

    # Without a Lightning LoRA, 4 steps would give mush: don't force it.
    payload = swarm.generate(QWEN, loras=[("style", 1.0)])
    assert payload["loras"] == "style"
    assert not {"steps", "cfgscale"} & payload.keys()


def test_qwen_edit_without_lightning_on_server(monkeypatch, capsys):
    swarm = FakeSwarm(monkeypatch, {f"{QWEN}.gguf": "qwen-image-edit-plus"}, loras=())
    payload = swarm.generate(QWEN)
    assert not {"loras", "steps", "cfgscale"} & payload.keys()
    assert "Lightning" in capsys.readouterr().err


def test_qwen_edit_rejects_a_fourth_ref(monkeypatch):
    swarm = FakeSwarm(monkeypatch, {f"{QWEN}.gguf": "qwen-image-edit-plus"})
    with pytest.raises(ProviderError, match="at most 3 reference images"):
        swarm.generate(QWEN, refs=4)
    assert swarm.payloads == []


def test_refs_on_klein_are_native(monkeypatch, capsys):
    swarm = FakeSwarm(monkeypatch, {f"{KLEIN}.safetensors": "flux.2-klein-4b"})
    payload = swarm.generate(KLEIN, refs=4, ref_mode="plus")
    assert len(payload["promptimages"]) == 4
    assert not {"useipadapter", "ipadapterweight", "loras"} & payload.keys()
    assert "only apply to SDXL" in capsys.readouterr().err


def test_other_edit_models_are_native(monkeypatch, capsys):
    swarm = FakeSwarm(monkeypatch, {"m.safetensors": "some-image-edit"})
    payload = swarm.generate("m", refs=4)
    assert len(payload["promptimages"]) == 4
    assert not {"useipadapter", "steps", "cfgscale"} & payload.keys()
    assert capsys.readouterr().err == ""


def test_klein_4b_gets_distilled_defaults(monkeypatch):
    swarm = FakeSwarm(
        monkeypatch,
        {f"{KLEIN}.safetensors": "flux.2-klein-4b", "dev.safetensors": "flux.2-dev"},
    )
    payload = swarm.generate(KLEIN)
    assert (payload["steps"], payload["cfgscale"]) == (4, 1)
    payload = swarm.generate(KLEIN, refs=0)
    assert (payload["steps"], payload["cfgscale"]) == (4, 1)
    payload = swarm.generate(KLEIN, refs=0, steps=8)
    assert (payload["steps"], payload["cfgscale"]) == (8, 1)
    payload = swarm.generate(KLEIN, steps=8, cfg_scale=2.5)
    assert (payload["steps"], payload["cfgscale"]) == (8, 2.5)
    # Dev isn't distilled the same way; leave it to the server.
    assert not {"steps", "cfgscale"} & swarm.generate("dev").keys()


@pytest.mark.parametrize(
    ("models", "fail"),
    [
        ({"m.safetensors": "some-new-arch"}, False),
        ({"m.safetensors": None}, False),
        ({"m.safetensors": "stable-diffusion-xl-v1-refiner"}, False),
        ({}, False),
        ({}, True),
    ],
)
def test_refs_on_unknown_architecture(monkeypatch, capsys, models, fail):
    swarm = FakeSwarm(monkeypatch, models)
    swarm.fail_listing = fail
    payload = swarm.generate("m")
    assert len(payload["promptimages"]) == 1
    assert "useipadapter" not in payload
    captured = capsys.readouterr()
    assert "reference" in captured.err
    assert captured.out == ""


def test_architecture_lookup_is_cached(monkeypatch):
    swarm = FakeSwarm(monkeypatch, {"sub/sd.safetensors": "stable-diffusion-v1"})
    swarm.generate("sd")  # bare name finds a model in a subfolder
    swarm.generate("sd")
    assert swarm.model_lookups == 1


def test_failed_architecture_lookup_is_not_cached(monkeypatch):
    swarm = FakeSwarm(monkeypatch)
    swarm.generate("sd")
    swarm.models = {"sd.safetensors": "stable-diffusion-v1"}
    assert "useipadapter" in swarm.generate("sd")


def test_no_refs_means_no_ref_params(monkeypatch):
    swarm = FakeSwarm(monkeypatch, {"sd.safetensors": "stable-diffusion-v1"})
    payload = swarm.generate("sd", refs=0, ref_mode="plus")
    assert not {"promptimages", "useipadapter", "steps", "cfgscale"} & payload.keys()


def test_no_lookup_when_nothing_is_left_to_decide(monkeypatch):
    swarm = FakeSwarm(monkeypatch)
    swarm.generate("sd", refs=0, steps=20, cfg_scale=7)
    swarm.generate(None, refs=0)
    assert swarm.model_lookups == 0


def test_failed_lookup_does_not_stop_a_plain_prompt(monkeypatch):
    swarm = FakeSwarm(monkeypatch)
    swarm.fail_listing = True
    assert "steps" not in swarm.generate(KLEIN, refs=0)


@pytest.mark.parametrize(
    ("reply", "works"),
    [({"result": True}, True), ({"result": False}, False), ({"error": "no"}, False)],
)
def test_swarmui_free_memory(monkeypatch, reply, works):
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append((url, json, headers))
        if url.endswith("/API/GetNewSession"):
            return FakeResponse({"session_id": "s-1"})
        return FakeResponse(reply)

    monkeypatch.setattr("limn.providers.swarmui.requests.post", fake_post)
    settings = {
        "provider": "swarmui", "base_url": "https://s.example.org", "api_key": "t",
    }
    if works:
        free_memory(settings)
    else:
        with pytest.raises(ProviderError):
            free_memory(settings)
    url, body, headers = sent[-1]
    assert url == "https://s.example.org/API/FreeBackendMemory"
    assert body == {"session_id": "s-1", "system_ram": True}
    assert headers == {"Authorization": "Bearer t"}


def test_hosted_providers_have_no_memory_to_free():
    with pytest.raises(ProviderError, match="no memory"):
        free_memory({"provider": "gemini"})


@pytest.mark.parametrize(
    "provider", [OpenAIProvider(), OpenAICompatibleProvider(), GeminiProvider()]
)
def test_other_providers_report_refs_unsupported(provider):
    request = GenerateRequest(prompt="x", refs=[PNG_BYTES])
    assert ("--ref", [PNG_BYTES]) in provider.unsupported(request)
