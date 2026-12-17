"""Core: turn settings + prompt into image files on disk."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from limn.providers import (
    REF_MODES,
    GeneratedImage,
    GenerateRequest,
    LoraInfo,
    get_provider,
    sniff_image,
)

_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

_SIZE_RE = re.compile(r"^(\d+)\s*[xX]\s*(\d+)$")


def parse_size(value: str) -> tuple[int, int]:
    """Parse '1024x1024' (or a bare '1024' meaning square) into (w, h)."""
    value = value.strip()
    if value.isdigit():
        side = int(value)
        return side, side
    match = _SIZE_RE.match(value)
    if not match:
        raise ValueError(f"Size must look like 1024x1024 (got {value!r})")
    return int(match.group(1)), int(match.group(2))


def _opt_float(value: Any) -> float | None:
    """None-preserving float cast (so an unset knob stays unset)."""
    return None if value is None else float(value)


def _opt_int(value: Any) -> int | None:
    """None-preserving int cast."""
    return None if value is None else int(value)


def _parse_loras(raw: Any) -> list[tuple[str, float]] | None:
    """Accept ['pixel-art-xl:1.0', ...] or [{'name':..., 'weight':...}, ...]."""
    if not raw:
        return None
    out: list[tuple[str, float]] = []
    for item in raw:
        if isinstance(item, str):
            name, _, w = item.partition(":")
            out.append((name.strip(), float(w) if w.strip() else 1.0))
        elif isinstance(item, dict):
            out.append((str(item["name"]), float(item.get("weight", 1.0))))
        else:
            raise ValueError(f"Bad lora entry: {item!r}")
    return out or None


def _check_refs(raw: Any) -> list[bytes] | None:
    """Reject non-images here, where the message can say which one is bad."""
    if not raw:
        return None
    refs = list(raw)
    for i, data in enumerate(refs, start=1):
        if not isinstance(data, bytes):
            raise ValueError(
                f"Reference image {i} must be bytes, not {type(data).__name__}"
            )
        if sniff_image(data) is None:
            raise ValueError(
                f"Reference image {i} is not a PNG, JPEG, WebP or GIF file"
            )
    return refs


def read_refs(paths: list[str]) -> list[bytes]:
    """Load reference images from disk."""
    refs: list[bytes] = []
    for path in paths:
        try:
            refs.append(Path(path).expanduser().read_bytes())
        except OSError as e:
            raise ValueError(
                f"Cannot read reference image {path}: {e.strerror}"
            ) from e
    return refs


def build_request(prompt: str, settings: dict[str, Any]) -> GenerateRequest:
    """Build a provider request from resolved settings."""
    size = settings.get("size") or [1024, 1024]
    if isinstance(size, (list, tuple)) and len(size) == 2:
        width, height = int(size[0]), int(size[1])
    else:
        raise ValueError(f"size must be [width, height], got {size!r}")

    ref_mode = settings.get("ref_mode") or None
    if ref_mode is not None and ref_mode not in REF_MODES:
        raise ValueError(
            f"Reference mode must be one of {', '.join(REF_MODES)} "
            f"(got {ref_mode!r})"
        )

    seed = settings.get("seed")
    return GenerateRequest(
        prompt=prompt,
        size=(width, height),
        count=int(settings.get("count") or 1),
        seed=int(seed) if seed is not None else None,
        negative=settings.get("negative") or None,
        model=settings.get("model") or None,
        base_url=settings.get("base_url") or None,
        api_key=settings.get("api_key") or None,
        username=settings.get("username") or None,
        password=settings.get("password") or None,
        timeout=float(settings.get("timeout") or 180),
        loras=_parse_loras(settings.get("loras")),
        cfg_scale=_opt_float(settings.get("cfg_scale")),
        steps=_opt_int(settings.get("steps")),
        sampler=settings.get("sampler") or None,
        scheduler=settings.get("scheduler") or None,
        refs=_check_refs(settings.get("refs")),
        ref_mode=ref_mode,
        ref_weight=_opt_float(settings.get("ref_weight")),
    )


def _provider_for(settings: dict[str, Any]):
    # A named endpoint block may set 'type' to pick the provider class while
    # 'provider' stays the user-facing label (e.g. two SwarmUI servers).
    provider_name = settings.get("type") or settings.get("provider")
    if not provider_name:
        raise ValueError(
            "No provider configured. Set 'provider:' in ~/.limn.yaml "
            "(run 'limn --init-config' for a template) or pass --provider."
        )
    return get_provider(str(provider_name))


def generate(
    prompt: str,
    settings: dict[str, Any],
    refs: list[bytes] | None = None,
    ref_mode: str | None = None,
    ref_weight: float | None = None,
) -> list[GeneratedImage]:
    """Generate images for a prompt using the provider named in settings.

    ``refs`` are reference images as raw file bytes (PNG, JPEG, WebP or GIF).
    ``ref_mode`` ("standard", "plus" or "face") and ``ref_weight`` tune how
    closely adapter-based models follow them. Each argument, when given,
    overrides the settings key of the same name.
    """
    overrides = {"refs": refs, "ref_mode": ref_mode, "ref_weight": ref_weight}
    settings = {
        **settings,
        **{k: v for k, v in overrides.items() if v is not None},
    }
    return _provider_for(settings).generate(build_request(prompt, settings))


def list_models(settings: dict[str, Any]) -> list[str]:
    """Model names offered by the provider named in settings."""
    return _provider_for(settings).list_models(build_request("", settings))


def list_loras(settings: dict[str, Any]) -> list[LoraInfo]:
    """LoRAs offered by the provider named in settings."""
    return _provider_for(settings).list_loras(build_request("", settings))


def free_memory(settings: dict[str, Any]) -> None:
    """Unload the models the provider named in settings is holding.

    Worth doing before switching to another large model. It affects everybody
    who uses the server, whose next image then waits for a model to load.
    """
    _provider_for(settings).free_memory(build_request("", settings))


def read_prompts(source: str) -> list[str]:
    """Read prompts from a file (or stdin when source is '-'), one per line.

    Blank lines and ``#`` comments are skipped, so a prompt list can be
    annotated. Returns the prompts in file order.
    """
    if source == "-":
        text = sys.stdin.read()
    else:
        path = Path(source)
        if not path.exists():
            raise ValueError(f"Prompt file not found: {source}")
        text = path.read_text(encoding="utf-8")
    prompts = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not prompts:
        raise ValueError(f"No prompts found in {source}")
    return prompts


def metadata_for(
    prompt: str, settings: dict[str, Any], image: GeneratedImage
) -> dict[str, Any]:
    """Reproducibility sidecar: the params that produced one image.

    Only non-empty generation fields are recorded (a clean, diffable record).
    """
    meta: dict[str, Any] = {
        "prompt": prompt,
        "provider": settings.get("provider"),
    }
    if settings.get("type"):
        meta["type"] = settings["type"]
    if settings.get("model"):
        meta["model"] = settings["model"]
    size = settings.get("size")
    if size:
        meta["size"] = list(size)
    seed = image.seed if image.seed is not None else settings.get("seed")
    if seed is not None:
        meta["seed"] = seed
    for key in ("negative", "loras", "cfg_scale", "steps", "sampler", "scheduler"):
        value = settings.get(key)
        if value is not None:
            meta[key] = value
    refs = settings.get("refs")
    if refs:
        # Hashes identify the exact files without copying them or their paths.
        meta["refs"] = [f"sha256:{hashlib.sha256(r).hexdigest()}" for r in refs]
        for key in ("ref_mode", "ref_weight"):
            if settings.get(key) is not None:
                meta[key] = settings[key]
    return meta


def write_metadata(image_path: Path, metadata: dict[str, Any]) -> Path:
    """Write a ``<image>.json`` sidecar next to an image; return its path."""
    sidecar = image_path.with_suffix(image_path.suffix + ".json")
    sidecar.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return sidecar


def image_extension(data: bytes) -> str:
    """File extension from magic bytes (providers return raw image blobs)."""
    return _EXTENSIONS.get(sniff_image(data) or "", ".png")


def slugify(text: str, max_length: int = 40) -> str:
    """Filesystem-safe slug of a prompt for default output names."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:max_length].rstrip("-")
    return slug or "image"


def unique_path(path: Path) -> Path:
    """Avoid clobbering existing files by appending -2, -3, ..."""
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not find a free filename near {path}")


def save_images(
    images: list[GeneratedImage], prompt: str, out: str | None = None
) -> list[Path]:
    """Write image bytes to disk and return the saved paths.

    - no --out: <prompt-slug>.png in the cwd (never overwrites; -2, -3, ...)
    - --out with one image: exactly that path
    - --out with several: stem-1.ext, stem-2.ext, ...
    """
    paths: list[Path] = []
    if out is None:
        base = Path(slugify(prompt))
        for image in images:
            target = unique_path(base.with_suffix(image_extension(image.data)))
            target.write_bytes(image.data)
            paths.append(target)
        return paths

    out_path = Path(out)
    if out_path.parent != Path("."):
        out_path.parent.mkdir(parents=True, exist_ok=True)

    if len(images) == 1:
        target = out_path if out_path.suffix else out_path.with_suffix(
            image_extension(images[0].data)
        )
        target.write_bytes(images[0].data)
        return [target]

    for i, image in enumerate(images, start=1):
        suffix = out_path.suffix or image_extension(image.data)
        target = out_path.with_name(f"{out_path.stem}-{i}{suffix}")
        target.write_bytes(image.data)
        paths.append(target)
    return paths
