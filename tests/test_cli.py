"""CLI end-to-end with a faked provider."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from limn import __version__
from limn.cli import app
from limn.providers import GeneratedImage, ImageProvider, LoraInfo
from tests.conftest import JPEG_BYTES, PNG_BYTES

runner = CliRunner()


def all_output(result) -> str:
    """stdout + stderr regardless of click version's capture behavior."""
    try:
        return result.output + result.stderr
    except (ValueError, AttributeError):
        return result.output


class FakeProvider(ImageProvider):
    name = "fake"

    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        return [GeneratedImage(PNG_BYTES) for _ in range(request.count)]

    def list_loras(self, request):
        return [
            LoraInfo(
                name="styles/watercolor-v2",
                trigger_phrase="w4t3rc0l0r style",
                description="Soft watercolor washes.",
            ),
            LoraInfo(name="pixel-art-xl"),
        ]


@pytest.fixture
def fake_provider(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr("limn.core.get_provider", lambda name: provider)
    return provider


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_no_args_shows_help(isolated_config):
    result = runner.invoke(app, [])
    assert "generate" in all_output(result)
    assert "serve" in all_output(result)


def test_generate_subcommand_without_prompt_errors(isolated_config):
    result = runner.invoke(app, ["generate"])
    assert result.exit_code == 2


def test_explicit_generate_subcommand(isolated_config, fake_provider):
    _, cwd = isolated_config
    result = runner.invoke(app, ["generate", "a fox", "--provider", "fake"])
    assert result.exit_code == 0, result.output
    assert (cwd / "a-fox.png").exists()


def test_no_provider_is_a_helpful_error(isolated_config, fake_provider):
    result = runner.invoke(app, ["a red bicycle"])
    assert result.exit_code == 2
    assert "provider" in all_output(result).lower()


def test_generate_to_out_file(isolated_config, fake_provider, tmp_path):
    out = tmp_path / "bike.png"
    result = runner.invoke(
        app,
        ["a red bicycle", "--provider", "fake", "-o", str(out), "--seed", "7"],
    )
    assert result.exit_code == 0, result.output
    assert out.read_bytes() == PNG_BYTES
    assert "bike.png" in result.output
    assert fake_provider.requests[0].seed == 7
    assert fake_provider.requests[0].prompt == "a red bicycle"


def test_flags_override_config(isolated_config, fake_provider):
    _, cwd = isolated_config
    (cwd / "limn.yaml").write_text(
        "provider: swarmui\nsize: [512, 512]\ncount: 1\n"
    )
    result = runner.invoke(
        app, ["a fox", "--size", "1024x768", "--count", "2"]
    )
    assert result.exit_code == 0, result.output
    request = fake_provider.requests[0]
    assert request.size == (1024, 768)
    assert request.count == 2
    # Two images -> numbered names derived from the prompt slug.
    assert (cwd / "a-fox.png").exists() or (cwd / "a-fox-1.png").exists()


def test_default_output_name(isolated_config, fake_provider):
    _, cwd = isolated_config
    result = runner.invoke(app, ["A Red Bicycle!", "--provider", "fake"])
    assert result.exit_code == 0, result.output
    assert (cwd / "a-red-bicycle.png").exists()


def test_models_loras_flag(isolated_config, fake_provider):
    result = runner.invoke(app, ["models", "--loras", "--provider", "fake"])
    assert result.exit_code == 0, result.output
    assert "styles/watercolor-v2" in result.output
    assert "trigger: w4t3rc0l0r style" in result.output
    assert "Soft watercolor washes." in result.output
    assert "pixel-art-xl" in result.output


def test_models_loras_unsupported_provider_errors(isolated_config, monkeypatch):
    # A provider without LoRA support (the base default) exits non-zero.
    class NoLoraProvider(ImageProvider):
        name = "nolora"

        def generate(self, request):
            return []

    monkeypatch.setattr("limn.core.get_provider", lambda name: NoLoraProvider())
    result = runner.invoke(app, ["models", "--loras", "--provider", "nolora"])
    assert result.exit_code == 1
    assert "no LoRA support" in all_output(result)


def test_init_config(isolated_config):
    _, cwd = isolated_config
    result = runner.invoke(app, ["--init-config"])
    assert result.exit_code == 0
    assert (cwd / "limn.yaml").exists()
    # Second run refuses to overwrite.
    result = runner.invoke(app, ["--init-config"])
    assert result.exit_code == 1


def test_ref_flags_reach_the_provider(isolated_config, fake_provider):
    _, cwd = isolated_config
    (cwd / "a.png").write_bytes(PNG_BYTES)
    (cwd / "b.jpg").write_bytes(JPEG_BYTES)
    result = runner.invoke(
        app,
        ["a fox", "-p", "fake", "--ref", "a.png", "--ref", "b.jpg"]
        + ["--ref-mode", "face", "--ref-weight", "0.3", "-M"],
    )
    assert result.exit_code == 0, all_output(result)
    request = fake_provider.requests[0]
    assert request.refs == [PNG_BYTES, JPEG_BYTES]
    assert request.ref_mode == "face"
    assert request.ref_weight == 0.3
    meta = json.loads((cwd / "a-fox.png.json").read_text())
    assert len(meta["refs"]) == 2
    assert meta["refs"][0].startswith("sha256:")
    assert meta["ref_mode"] == "face"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--ref", "missing.png"], "missing.png"),
        (["--ref", "notes.txt"], "not a PNG"),
        (["--ref", "a.png", "--ref-mode", "huge"], "standard, plus, face"),
    ],
)
def test_bad_refs_fail_before_generating(
    isolated_config, fake_provider, args, message
):
    _, cwd = isolated_config
    (cwd / "a.png").write_bytes(PNG_BYTES)
    (cwd / "notes.txt").write_text("hello")
    result = runner.invoke(app, ["a fox", "-p", "fake", *args])
    assert result.exit_code == 1
    assert message in all_output(result)
    assert fake_provider.requests == []
