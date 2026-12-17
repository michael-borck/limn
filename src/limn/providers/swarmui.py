"""SwarmUI native-API provider (self-hosted).

SwarmUI does not speak the OpenAI /v1/images shape, so this uses its
GetNewSession -> GenerateText2Image -> fetch-path flow. Same approach as
slide-stream's SwarmUI provider, reduced to prompt-in / bytes-out.
"""

from __future__ import annotations

import base64
import os
import re
from dataclasses import replace
from typing import Any

import requests

from limn.providers.base import (
    GeneratedImage,
    GenerateRequest,
    ImageProvider,
    LoraInfo,
    ProviderError,
    err_console,
    sniff_image,
)

# Model files are listed with their weight-file extension, but the generate
# API wants the bare name (e.g. "juggernautXL_v9", not "...safetensors").
_WEIGHT_EXTENSIONS = (".safetensors", ".ckpt", ".sft", ".gguf")

# --ref-mode -> SwarmUI's "useipadapter" preset. The server matches these
# strings exactly.
_IP_ADAPTER_PRESETS = {
    "standard": "STANDARD (medium strength)",
    "plus": "PLUS (high strength)",
    "face": "PLUS FACE (portraits)",
}
# Gentler than SwarmUI's own default of 1, which copies the reference's pose
# and framing instead of its style and subject.
_DEFAULT_REF_WEIGHT = 0.5

_QWEN_EDIT_MAX_REFS = 3
# Distillation LoRA: Qwen-Image-Edit in 4 steps instead of ~40.
_QWEN_EDIT_LORA = "qwen/Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16"

# (base_url, model) -> architecture. Module level because a provider instance
# only lives for one call; this spans a CLI batch or a `limn serve` run.
_architectures: dict[tuple[str, str], str] = {}


def _ref_family(architecture: str | None, model: str) -> str | None:
    """How a model takes reference images: 'ip-adapter', 'qwen-edit', 'native'.

    None means unknown. Architecture ids are SwarmUI's model class ids.
    """
    arch = (architecture or "").lower()
    if "refiner" in arch:
        return None
    if arch.startswith(("stable-diffusion-v1", "stable-diffusion-xl")):
        return "ip-adapter"
    # Plain and edit Qwen-Image weights look alike, so a server may register an
    # edit checkpoint as plain "qwen-image"; let the filename settle it.
    if arch.startswith("qwen-image-edit") or (
        arch == "qwen-image" and "edit" in model.lower()
    ):
        return "qwen-edit"
    if arch.startswith("flux.2") or "-edit" in arch:
        return "native"
    return None


def _note(message: str) -> None:
    err_console.print(f"Note: {message}", markup=False)


def _with_fast_sampling(request: GenerateRequest) -> GenerateRequest:
    """4 steps at cfg 1, for distilled models, where the user set nothing."""
    return replace(
        request,
        steps=4 if request.steps is None else request.steps,
        cfg_scale=1.0 if request.cfg_scale is None else request.cfg_scale,
    )


def _data_url(data: bytes) -> str:
    mime = sniff_image(data) or "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _strip_weight_extension(name: str) -> str:
    for ext in _WEIGHT_EXTENSIONS:
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def _clean_text(value: Any) -> str | None:
    """Model descriptions are often Civitai HTML; flatten to one plain line."""
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = " ".join(text.split())
    return text or None


class SwarmUIProvider(ImageProvider):
    name = "swarmui"
    supports_advanced = True
    supports_refs = True

    def _connection(self, request: GenerateRequest) -> tuple[str, dict[str, str]]:
        base_url = request.base_url or os.getenv("SWARMUI_BASE_URL")
        if not base_url:
            raise ProviderError(
                "SwarmUI needs a base_url (config 'base_url', "
                "providers.swarmui.base_url, or SWARMUI_BASE_URL)."
            )
        # Two auth styles, auto-detected: HTTP Basic (a reverse proxy in front
        # of SwarmUI) takes precedence when a username+password pair is given;
        # otherwise a bearer token (SwarmUI's own token). Neither -> no header.
        api_key = request.api_key or os.getenv("SWARMUI_TOKEN")
        username = request.username or os.getenv("SWARMUI_USER")
        password = request.password or os.getenv("SWARMUI_PASS")
        headers: dict[str, str] = {}
        if username and password:
            token = base64.b64encode(f"{username}:{password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        elif api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return base_url.rstrip("/"), headers

    def _new_session(self, base_url: str, headers: dict[str, str]) -> str:
        response = requests.post(
            f"{base_url}/API/GetNewSession",
            json={},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        return str(response.json()["session_id"])

    def _list_files(
        self,
        base_url: str,
        headers: dict[str, str],
        session_id: str,
        subtype: str,
        depth: int = 10,
    ) -> list[dict[str, Any]]:
        """Raw /API/ListModels entries of one subtype (named files only)."""
        response = requests.post(
            f"{base_url}/API/ListModels",
            json={
                "session_id": session_id,
                "path": "",
                "depth": depth,
                "subtype": subtype,
                "sortBy": "Name",
            },
            headers=headers,
            timeout=60,
        )
        response.raise_for_status()
        files = response.json().get("files") or []
        return [f for f in files if isinstance(f, dict) and f.get("name")]

    def _known_loras(
        self, base_url: str, headers: dict[str, str], session_id: str
    ) -> set[str] | None:
        """LoRA names the server registers, lowercased; None if unknowable.

        Best-effort: a failed lookup returns None so validation is skipped
        rather than blocking a generation that would otherwise succeed. The
        server registers a LoRA under its filename minus extension, sometimes
        with a subfolder prefix — index both the full path and its basename.
        """
        try:
            files = self._list_files(base_url, headers, session_id, "LoRA")
        except (requests.RequestException, KeyError, ValueError):
            return None
        known: set[str] = set()
        for f in files:
            name = _strip_weight_extension(str(f["name"]))
            known.add(name.lower())
            known.add(name.rsplit("/", 1)[-1].lower())
        return known

    def _validate_loras(
        self,
        request: GenerateRequest,
        base_url: str,
        headers: dict[str, str],
        session_id: str,
    ) -> None:
        """Fail loudly on a typo'd LoRA (SwarmUI silently no-ops unknown ones)."""
        if not request.loras:
            return
        known = self._known_loras(base_url, headers, session_id)
        if known is None:
            return  # couldn't enumerate; don't block generation
        for name, _ in request.loras:
            candidate = _strip_weight_extension(name).lower()
            if candidate not in known and candidate.rsplit("/", 1)[-1] not in known:
                raise ProviderError(f"LoRA not found on server: {name}")

    def _architecture(
        self, model: str, base_url: str, headers: dict[str, str], session_id: str
    ) -> str | None:
        """The server's architecture id for a model; None if it can't say.

        Only successful lookups are cached, so a model added (or given metadata)
        while `limn serve` runs is picked up.
        """
        key = (base_url, model)
        if key in _architectures:
            return _architectures[key]
        try:
            files = self._list_files(base_url, headers, session_id, "Stable-Diffusion")
        except (requests.RequestException, KeyError, ValueError):
            return None
        wanted = _strip_weight_extension(model).lower()
        by_name = {_strip_weight_extension(str(f["name"])).lower(): f for f in files}
        entry = by_name.get(wanted)
        if entry is None:  # accept a bare name for a model in a subfolder
            entry = next(
                (f for n, f in by_name.items() if n.rsplit("/", 1)[-1] == wanted),
                None,
            )
        architecture = entry.get("architecture") if entry else None
        if not architecture:
            return None
        _architectures[key] = str(architecture)
        return _architectures[key]

    def _apply_refs(
        self,
        request: GenerateRequest,
        payload: dict[str, Any],
        base_url: str,
        headers: dict[str, str],
        session_id: str,
    ) -> GenerateRequest:
        """Add reference images to ``payload`` the way this model wants them.

        Returns the request, with model-specific defaults filled in.
        """
        refs = request.refs or []
        model = request.model or ""
        architecture = (
            self._architecture(model, base_url, headers, session_id) if model else None
        )
        family = _ref_family(architecture, model)

        if family == "qwen-edit" and len(refs) > _QWEN_EDIT_MAX_REFS:
            raise ProviderError(
                f"{model} takes at most {_QWEN_EDIT_MAX_REFS} reference images "
                f"(got {len(refs)})."
            )
        payload["promptimages"] = [_data_url(data) for data in refs]

        if family == "ip-adapter":
            mode = request.ref_mode or "standard"
            if mode not in _IP_ADAPTER_PRESETS:
                raise ProviderError(f"Unknown reference mode: {mode}")
            payload["useipadapter"] = _IP_ADAPTER_PRESETS[mode]
            payload["ipadapterweight"] = (
                _DEFAULT_REF_WEIGHT
                if request.ref_weight is None
                else request.ref_weight
            )
            return request

        if family is None:
            _note(
                f"don't know how {model or 'the default model'} "
                f"(architecture: {architecture or 'unknown'}) uses reference "
                "images; sending them as is, and it may ignore them."
            )
        if request.ref_mode is not None or request.ref_weight is not None:
            _note("reference mode and weight only apply to SDXL/SD1.5 models; ignoring.")
        if family == "qwen-edit":
            return self._qwen_edit_defaults(request, base_url, headers, session_id)
        return request

    def _qwen_edit_defaults(
        self,
        request: GenerateRequest,
        base_url: str,
        headers: dict[str, str],
        session_id: str,
    ) -> GenerateRequest:
        """Fill in the fast 4-step setup wherever the user left a gap.

        4 steps at cfg 1 only works with a Lightning LoRA, so if one isn't in
        play (the user chose other LoRAs, or the server lacks ours) steps and
        cfg are left alone.
        """
        loras = request.loras
        if not loras:
            known = self._known_loras(base_url, headers, session_id)
            basename = _QWEN_EDIT_LORA.rsplit("/", 1)[-1].lower()
            if known is not None and basename not in known:
                _note(
                    f"the server has no {_QWEN_EDIT_LORA} LoRA, so this will be "
                    "slow; try --steps 40."
                )
                return request
            loras = [(_QWEN_EDIT_LORA, 1.0)]
        elif not any("lightning" in name.lower() for name, _ in loras):
            return request
        return _with_fast_sampling(replace(request, loras=loras))

    def list_models(self, request: GenerateRequest) -> list[str]:
        base_url, headers = self._connection(request)
        try:
            session_id = self._new_session(base_url, headers)
            files = self._list_files(
                base_url, headers, session_id, "Stable-Diffusion", depth=5
            )
            return [_strip_weight_extension(str(f["name"])) for f in files]
        except (requests.RequestException, KeyError, ValueError) as e:
            raise ProviderError(f"SwarmUI error: {e}") from e

    def list_loras(self, request: GenerateRequest) -> list[LoraInfo]:
        """LoRAs with the metadata SwarmUI stores per model file.

        trigger_phrase comes from the server's model metadata (often imported
        from Civitai's "trained words", or hand-edited in SwarmUI's model
        editor). A file the server has no metadata for yields bare name only.
        """
        base_url, headers = self._connection(request)
        try:
            session_id = self._new_session(base_url, headers)
            files = self._list_files(base_url, headers, session_id, "LoRA")
        except (requests.RequestException, KeyError, ValueError) as e:
            raise ProviderError(f"SwarmUI error: {e}") from e
        loras: list[LoraInfo] = []
        for f in files:
            description = _clean_text(f.get("description"))
            usage_hint = _clean_text(f.get("usage_hint"))
            if usage_hint:
                description = (
                    f"{description} ({usage_hint})" if description else usage_hint
                )
            loras.append(
                LoraInfo(
                    name=_strip_weight_extension(str(f["name"])),
                    trigger_phrase=_clean_text(f.get("trigger_phrase")),
                    description=description,
                )
            )
        return loras

    def free_memory(self, request: GenerateRequest) -> None:
        base_url, headers = self._connection(request)
        try:
            response = requests.post(
                f"{base_url}/API/FreeBackendMemory",
                json={
                    "session_id": self._new_session(base_url, headers),
                    "system_ram": True,
                },
                headers=headers,
                timeout=60,
            )
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, KeyError, ValueError) as e:
            raise ProviderError(f"SwarmUI error: {e}") from e
        # SwarmUI reports its own errors with a 200.
        if data.get("error") or data.get("result") is False:
            raise ProviderError(f"SwarmUI could not free its memory ({data})")

    def generate(self, request: GenerateRequest) -> list[GeneratedImage]:
        base_url, headers = self._connection(request)

        try:
            session = requests.post(
                f"{base_url}/API/GetNewSession",
                json={},
                headers=headers,
                timeout=30,
            )
            session.raise_for_status()
            session_id = session.json()["session_id"]

            width, height = request.size
            payload: dict[str, Any] = {
                "session_id": session_id,
                "prompt": request.prompt,
                "images": request.count,
                "width": width,
                "height": height,
            }
            if request.model:
                payload["model"] = request.model
            if request.seed is not None:
                payload["seed"] = request.seed
            if request.negative:
                payload["negativeprompt"] = request.negative
            if request.refs:
                request = self._apply_refs(
                    request, payload, base_url, headers, session_id
                )

            if (
                request.model
                and (request.steps is None or request.cfg_scale is None)
                and self._architecture(request.model, base_url, headers, session_id)
                == "flux.2-klein-4b"
            ):
                # Distilled: SwarmUI's general defaults (20 steps, cfg 7) are
                # slow and give burnt, blocky images.
                request = _with_fast_sampling(request)

            if request.loras:
                self._validate_loras(request, base_url, headers, session_id)
                # SwarmUI wants comma-separated, index-aligned names + weights.
                payload["loras"] = ",".join(n for n, _ in request.loras)
                payload["loraweights"] = ",".join(
                    f"{w:g}" for _, w in request.loras
                )
            if request.cfg_scale is not None:
                payload["cfgscale"] = request.cfg_scale
            if request.steps is not None:
                payload["steps"] = request.steps
            if request.sampler:
                payload["sampler"] = request.sampler
            if request.scheduler:
                payload["scheduler"] = request.scheduler

            gen = requests.post(
                f"{base_url}/API/GenerateText2Image",
                json=payload,
                headers=headers,
                timeout=request.timeout,
            )
            gen.raise_for_status()
            data = gen.json()
            paths = data.get("images")
            if not paths:
                raise ProviderError(f"SwarmUI returned no images ({data})")

            images: list[GeneratedImage] = []
            for path in paths:
                img = requests.get(
                    f"{base_url}/{str(path).lstrip('/')}",
                    headers=headers,
                    timeout=request.timeout,
                )
                img.raise_for_status()
                images.append(GeneratedImage(data=img.content, seed=request.seed))
            return images

        except ProviderError:
            raise
        except (requests.RequestException, KeyError, ValueError) as e:
            raise ProviderError(f"SwarmUI error: {e}") from e
