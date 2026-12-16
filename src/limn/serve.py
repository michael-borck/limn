"""Limn web UI: a single page, generate / view / save / delete / regenerate.

Privacy model (SPEC §2/§7): the session gallery lives in this process's
memory only — nothing is written to disk unless the user clicks Save, and
nothing is logged. Binds localhost by default; an optional token gates
hosted instances.

Requires the [serve] extra: pip install 'limn[serve]'
"""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import base64
import binascii
import secrets
import threading
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from limn import __version__
from limn.config import ConfigurationError, resolve_settings
from limn.core import (
    generate,
    image_extension,
    list_loras,
    list_models,
    parse_size,
    slugify,
    unique_path,
)
from limn.providers import PROVIDERS, ProviderError

MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# In-memory gallery cap; oldest entries drop off. Keeps a long session from
# eating RAM while staying comfortably above what one sitting produces.
MAX_SESSION_IMAGES = 100

# Demo-mode guardrails (SPEC §3): friction-free (no token) but bounded, and
# truly non-storing — Save is disabled and images evaporate after a while.
DEMO_IMAGES_PER_HOUR = 10  # per client IP
DEMO_MAX_DIMENSION = 1024
DEMO_TTL_SECONDS = 15 * 60


@dataclass
class SessionImage:
    """One generated image, held in memory until saved or deleted."""

    id: str
    prompt: str
    seed: int | None
    provider: str
    data: bytes
    created: float
    # Effective, non-secret request params (model/size/seed/negative/advanced)
    # so the UI's "Again" can replay them. Never includes api_key/base_url.
    params: dict[str, Any] = field(default_factory=dict)
    # Reference images used, kept so "Again" can reuse them. Never listed by
    # the API, and gone when the image is deleted.
    refs: list[bytes] | None = None


class GeneratePayload(BaseModel):
    prompt: str = Field(min_length=1)
    provider: str | None = None
    model: str | None = None
    size: str | None = None  # "1024x1024"
    count: int = Field(default=1, ge=1, le=10)
    seed: int | None = None
    negative: str | None = None
    # Advanced controls (SwarmUI only; other providers warn + ignore).
    loras: list[str] | None = None  # "name:weight" entries
    cfg_scale: float | None = None
    steps: int | None = None
    sampler: str | None = None
    scheduler: str | None = None
    # Reference images: data URLs, or the id of a session image whose
    # references should be used again.
    refs: list[str] | None = None
    refs_from: str | None = None
    ref_mode: str | None = None
    ref_weight: float | None = None


class SavePayload(BaseModel):
    filename: str | None = None


class ModelsPayload(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = None


class LorasPayload(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = None


def _decode_refs(raw: list[str]) -> list[bytes]:
    """Reference images from data URLs (or bare base64)."""
    try:
        return [
            base64.b64decode(item.rpartition(",")[2], validate=True) for item in raw
        ]
    except (binascii.Error, ValueError) as e:
        raise HTTPException(
            status_code=400, detail="Reference images must be base64 data URLs"
        ) from e


def _params(settings: dict[str, Any], seed: int | None) -> dict[str, Any]:
    """The reproducible, non-secret request params for one generated image."""
    params: dict[str, Any] = {"provider": settings.get("provider")}
    if settings.get("model"):
        params["model"] = settings["model"]
    size = settings.get("size")
    if size:
        params["size"] = [int(size[0]), int(size[1])]
    if settings.get("count"):
        params["count"] = settings["count"]
    if seed is not None:
        params["seed"] = seed
    for key in ("negative", "cfg_scale", "steps", "sampler", "scheduler"):
        if settings.get(key) is not None:
            params[key] = settings[key]
    raw_loras = settings.get("loras")
    if raw_loras:
        # Normalize whatever shape config used into "name:weight" strings so
        # the UI can replay them through GeneratePayload.
        loras: list[str] = []
        for item in raw_loras:
            if isinstance(item, str):
                loras.append(item)
            elif isinstance(item, dict):
                loras.append(f"{item['name']}:{item.get('weight', 1):g}")
        params["loras"] = loras
    if settings.get("refs"):
        params["ref_count"] = len(settings["refs"])
        for key in ("ref_mode", "ref_weight"):
            if settings.get(key) is not None:
                params[key] = settings[key]
    return params


def _meta(item: SessionImage) -> dict[str, Any]:
    return {
        "id": item.id,
        "prompt": item.prompt,
        "seed": item.seed,
        "provider": item.provider,
        "created": item.created,
        "params": item.params,
    }


def create_app(
    config: dict[str, Any],
    token: str | None = None,
    out_dir: Path | None = None,
    demo: bool = False,
    demo_images_per_hour: int = DEMO_IMAGES_PER_HOUR,
    demo_ttl_seconds: float = DEMO_TTL_SECONDS,
) -> FastAPI:
    """Build the Limn web app around a loaded config.

    Demo mode is friction-free (no token) but bounded: provider/model locked
    to the server's config, one image per request capped at 1024px, a per-IP
    hourly budget, Save disabled, and gallery entries expire.
    """
    auth_token = "" if demo else (token or "")
    save_dir = (out_dir or Path.cwd()).resolve()
    index_html = (
        resources.files("limn").joinpath("serve_page.html").read_text("utf-8")
    )

    store: dict[str, SessionImage] = {}
    generation_log: dict[str, list[float]] = {}  # demo: client ip -> times
    lock = threading.Lock()

    def client_ip(request: Request) -> str:
        # Behind a reverse proxy the real IP is in X-Forwarded-For.
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def check_demo_budget(request: Request) -> None:
        ip = client_ip(request)
        now = time.time()
        with lock:
            recent = [t for t in generation_log.get(ip, []) if now - t < 3600]
            if len(recent) >= demo_images_per_hour:
                minutes = int((3600 - (now - recent[0])) // 60) + 1
                raise HTTPException(
                    status_code=429,
                    detail=f"Demo limit reached ({demo_images_per_hour} "
                    f"images/hour). Try again in ~{minutes} min — or run "
                    "Limn yourself, free and private: pip install limn",
                )
            recent.append(now)
            generation_log[ip] = recent

    def evict_expired() -> None:
        if not demo:
            return
        cutoff = time.time() - demo_ttl_seconds
        with lock:
            for key in [k for k, v in store.items() if v.created < cutoff]:
                del store[key]

    # No docs/openapi endpoints: this is an app page, not a public API.
    app = FastAPI(title="Limn", docs_url=None, redoc_url=None, openapi_url=None)

    # The desktop shell's settings sheet lives on the tauri:// origin and
    # talks to this server (e.g. to list models). Only those app-internal
    # origins are allowed; browsers are unaffected.
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["tauri://localhost", "http://tauri.localhost"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _supplied_token(request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:]
        return request.cookies.get("limn_token") or request.query_params.get(
            "token"
        )

    def require_token(request: Request) -> None:
        if auth_token and _supplied_token(request) != auth_token:
            raise HTTPException(status_code=401, detail="Invalid or missing token")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Response:
        if auth_token and _supplied_token(request) != auth_token:
            return HTMLResponse(
                "<h1>401</h1><p>This Limn instance needs a token: "
                "open /?token=&lt;token&gt;</p>",
                status_code=401,
            )
        response = HTMLResponse(index_html)
        # Move a URL token into a cookie so later /api calls carry it.
        if auth_token and request.query_params.get("token") == auth_token:
            response.set_cookie(
                "limn_token", auth_token, httponly=True, samesite="strict"
            )
        return response

    @app.get("/api/config", dependencies=[Depends(require_token)])
    def api_config() -> dict[str, Any]:
        info: dict[str, Any] = {
            "version": __version__,
            "provider": config.get("provider"),
            "providers": sorted(set(PROVIDERS)),
            # Which providers honor the advanced controls, so the UI can gate
            # the panel (e.g. hide LoRA/cfg for OpenAI/Gemini).
            "advanced": {
                name: cls.supports_advanced for name, cls in PROVIDERS.items()
            },
            "refs": {name: cls.supports_refs for name, cls in PROVIDERS.items()},
            "size": config.get("size") or [1024, 1024],
            "demo": demo,
        }
        if demo:
            info["limits"] = {
                "images_per_hour": demo_images_per_hour,
                "ttl_minutes": int(demo_ttl_seconds // 60),
            }
        return info

    @app.post("/api/models", dependencies=[Depends(require_token)])
    def api_models(payload: ModelsPayload | None = None) -> dict[str, Any]:
        overrides = payload or ModelsPayload()
        # Demo ignores overrides for the same reason generate does: visitors
        # must not use the host as a proxy to other backends/keys.
        provider_name = (
            config.get("provider")
            if demo
            else overrides.provider or config.get("provider")
        )
        if not provider_name:
            raise HTTPException(status_code=400, detail="No provider configured.")
        settings = resolve_settings(config, str(provider_name))
        if not demo:
            if overrides.base_url:
                settings["base_url"] = overrides.base_url
            if overrides.api_key:
                settings["api_key"] = overrides.api_key
        try:
            return {"models": list_models(settings), "provider": provider_name}
        except (ProviderError, ConfigurationError, ValueError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e

    @app.post("/api/loras", dependencies=[Depends(require_token)])
    def api_loras(payload: LorasPayload | None = None) -> dict[str, Any]:
        overrides = payload or LorasPayload()
        # Demo ignores overrides (visitors must not reach other backends/keys).
        provider_name = (
            config.get("provider")
            if demo
            else overrides.provider or config.get("provider")
        )
        if not provider_name:
            raise HTTPException(status_code=400, detail="No provider configured.")
        settings = resolve_settings(config, str(provider_name))
        if not demo:
            if overrides.base_url:
                settings["base_url"] = overrides.base_url
            if overrides.api_key:
                settings["api_key"] = overrides.api_key
        try:
            loras = list_loras(settings)
        except (ProviderError, ConfigurationError, ValueError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
        return {
            "provider": provider_name,
            "loras": [
                {
                    "name": lora.name,
                    "trigger_phrase": lora.trigger_phrase,
                    "description": lora.description,
                }
                for lora in loras
            ],
        }

    @app.get("/api/images", dependencies=[Depends(require_token)])
    def api_list() -> dict[str, Any]:
        evict_expired()
        with lock:
            return {"images": [_meta(item) for item in store.values()]}

    @app.post("/api/generate", dependencies=[Depends(require_token)])
    def api_generate(payload: GeneratePayload, request: Request) -> dict[str, Any]:
        evict_expired()
        # Demo locks provider and model to the server's config so visitors
        # can't route spend to other backends the host has keys for.
        provider_name = (
            config.get("provider")
            if demo
            else payload.provider or config.get("provider")
        )
        if not provider_name:
            raise HTTPException(
                status_code=400,
                detail="No provider configured. Set 'provider:' in "
                "~/.limn.yaml or pick one in Options.",
            )

        settings = resolve_settings(config, str(provider_name))
        if payload.model and not demo:
            settings["model"] = payload.model
        if payload.size:
            try:
                settings["size"] = list(parse_size(payload.size))
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        settings["count"] = payload.count
        if payload.seed is not None:
            settings["seed"] = payload.seed
        if payload.negative:
            settings["negative"] = payload.negative
        # Advanced controls: accepted outside demo only (demo is locked to the
        # server's config so visitors can't change how spend is generated).
        if not demo:
            if payload.loras:
                settings["loras"] = payload.loras
            if payload.cfg_scale is not None:
                settings["cfg_scale"] = payload.cfg_scale
            if payload.steps is not None:
                settings["steps"] = payload.steps
            if payload.sampler:
                settings["sampler"] = payload.sampler
            if payload.scheduler:
                settings["scheduler"] = payload.scheduler
            if payload.refs:
                settings["refs"] = _decode_refs(payload.refs)
            elif payload.refs_from:
                with lock:
                    source = store.get(payload.refs_from)
                if source is None or not source.refs:
                    raise HTTPException(
                        status_code=404,
                        detail="Those reference images are no longer in memory",
                    )
                settings["refs"] = source.refs
            if payload.ref_mode:
                settings["ref_mode"] = payload.ref_mode
            if payload.ref_weight is not None:
                settings["ref_weight"] = payload.ref_weight

        if demo:
            settings["count"] = 1
            width, height = settings.get("size") or [1024, 1024]
            settings["size"] = [
                min(int(width), DEMO_MAX_DIMENSION),
                min(int(height), DEMO_MAX_DIMENSION),
            ]
            check_demo_budget(request)

        try:
            images = generate(payload.prompt, settings)
        except (ProviderError, ConfigurationError, ValueError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e

        items: list[dict[str, Any]] = []
        with lock:
            for image in images:
                item = SessionImage(
                    id=secrets.token_urlsafe(8),
                    prompt=payload.prompt,
                    seed=image.seed,
                    provider=str(provider_name),
                    data=image.data,
                    created=time.time(),
                    params=_params(settings, image.seed),
                    refs=settings.get("refs"),
                )
                store[item.id] = item
                items.append(_meta(item))
            while len(store) > MAX_SESSION_IMAGES:
                del store[next(iter(store))]
        return {"images": items}

    @app.get("/api/images/{image_id}", dependencies=[Depends(require_token)])
    def api_image(image_id: str, download: bool = False) -> Response:
        evict_expired()
        with lock:
            item = store.get(image_id)
        if item is None:
            raise HTTPException(status_code=404, detail="No such image")
        ext = image_extension(item.data)
        headers = {}
        if download:
            headers["Content-Disposition"] = (
                f'attachment; filename="{slugify(item.prompt)}{ext}"'
            )
        return Response(
            content=item.data,
            media_type=MEDIA_TYPES.get(ext, "image/png"),
            headers=headers,
        )

    @app.delete("/api/images/{image_id}", dependencies=[Depends(require_token)])
    def api_delete(image_id: str) -> dict[str, Any]:
        with lock:
            if image_id not in store:
                raise HTTPException(status_code=404, detail="No such image")
            del store[image_id]
        return {"deleted": image_id}

    @app.post(
        "/api/images/{image_id}/save", dependencies=[Depends(require_token)]
    )
    def api_save(image_id: str, payload: SavePayload | None = None) -> dict[str, Any]:
        if demo:
            raise HTTPException(
                status_code=403,
                detail="The demo stores nothing server-side — use Download, "
                "or run Limn locally: pip install limn",
            )
        with lock:
            item = store.get(image_id)
        if item is None:
            raise HTTPException(status_code=404, detail="No such image")

        ext = image_extension(item.data)
        requested = (payload.filename or "").strip() if payload else ""
        if requested:
            # Basename only — the browser must not choose directories.
            name = Path(requested).name
            if not name or name.startswith("."):
                raise HTTPException(status_code=400, detail="Bad filename")
            if not Path(name).suffix:
                name += ext
        else:
            name = slugify(item.prompt) + ext

        save_dir.mkdir(parents=True, exist_ok=True)
        target = unique_path(save_dir / name)
        target.write_bytes(item.data)
        return {"path": str(target)}

    return app
