"""Provider abstraction: a prompt goes in, image bytes come out.

Providers are thin clients over one backend each. They raise ProviderError on
any failure — Limn is an image tool, so it fails loudly rather than degrading
to a placeholder.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from rich.console import Console

err_console = Console(stderr=True, style="yellow")


# How strongly an adapter-based model should follow a reference image.
REF_MODES = ("standard", "plus", "face")


def sniff_image(data: bytes) -> str | None:
    """MIME type from magic bytes; None if it isn't a format backends accept."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


class ProviderError(Exception):
    """Raised when a provider cannot generate images."""


@dataclass
class GenerateRequest:
    """Everything a provider needs for one generation."""

    prompt: str
    size: tuple[int, int] = (1024, 1024)
    count: int = 1
    seed: int | None = None
    negative: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    username: str | None = None
    password: str | None = None
    timeout: float = 180.0
    # Advanced generation controls (provider-dependent; see unsupported()).
    loras: list[tuple[str, float]] | None = None  # (name, weight) pairs
    cfg_scale: float | None = None
    steps: int | None = None
    sampler: str | None = None
    scheduler: str | None = None
    # Reference images, as raw file bytes. Mode and weight only mean something
    # to adapter-based models; editing models take the images as they are.
    refs: list[bytes] | None = None
    ref_mode: str | None = None  # one of REF_MODES
    ref_weight: float | None = None


@dataclass
class GeneratedImage:
    """One generated image plus whatever the backend reported about it."""

    data: bytes
    seed: int | None = None


@dataclass
class LoraInfo:
    """One LoRA the backend offers, plus whatever metadata it stores.

    trigger_phrase/description are None when the server has no metadata for
    the file — absence means "unknown", not "no trigger needed".
    """

    name: str
    trigger_phrase: str | None = None
    description: str | None = None


class ImageProvider(ABC):
    """One backend: turn a GenerateRequest into image bytes."""

    name: str = "base"
    # Whether this backend honors the advanced generation controls (LoRA /
    # cfg / steps / sampler / scheduler). SwarmUI does; hosted image APIs
    # generally ignore them (see unsupported()).
    supports_advanced: bool = False
    # Whether this backend accepts reference images (--ref).
    supports_refs: bool = False

    @abstractmethod
    def generate(self, request: GenerateRequest) -> list[GeneratedImage]:
        """Generate ``request.count`` images. Raises ProviderError on failure."""
        raise NotImplementedError

    def list_models(self, request: GenerateRequest) -> list[str]:
        """Model names this backend offers (prompt in ``request`` is unused).

        Raises ProviderError on failure or when the backend can't enumerate.
        """
        raise ProviderError(f"Provider '{self.name}' cannot list models.")

    def list_loras(self, request: GenerateRequest) -> list[LoraInfo]:
        """LoRAs this backend offers (prompt in ``request`` is unused).

        Raises ProviderError on failure or when the backend has no LoRA
        concept (hosted APIs like OpenAI/Gemini).
        """
        raise ProviderError(f"Provider '{self.name}' has no LoRA support.")

    def free_memory(self, request: GenerateRequest) -> None:
        """Ask the backend to unload its models (prompt in ``request`` is unused).

        Raises ProviderError on failure or when the backend isn't one whose
        memory is the user's concern (hosted APIs like OpenAI/Gemini).
        """
        raise ProviderError(f"Provider '{self.name}' has no memory to free.")

    def warn_unsupported(self, request: GenerateRequest) -> None:
        """Tell the user (stderr) about request fields this backend ignores."""
        for label, value in self.unsupported(request):
            if value is not None:
                err_console.print(
                    f"Note: provider '{self.name}' does not support "
                    f"{label}; ignoring."
                )

    def unsupported(self, request: GenerateRequest) -> list[tuple[str, object]]:
        """(label, value) pairs of request fields this backend ignores."""
        return []

    def _advanced_unsupported(
        self, request: GenerateRequest
    ) -> list[tuple[str, object]]:
        """The SwarmUI-only knobs; providers that lack them mix this in."""
        return [
            ("--lora", request.loras),
            ("--cfg", request.cfg_scale),
            ("--steps", request.steps),
            ("--sampler", request.sampler),
            ("--scheduler", request.scheduler),
        ]
