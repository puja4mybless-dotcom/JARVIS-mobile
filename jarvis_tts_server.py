#!/usr/bin/env python3
"""
J.A.R.V.I.S. Bulletproof Streaming TTS Engine
Tier 1 (Primary): Official Google Gen AI SDK (`google-genai`) streaming Gemini TTS
                  with voice `Puck`, persistent cooldown tracking, and automatic
                  fallback across active Gemini TTS models:
                    gemini-3.8-flash-lite-tts
                    gemini-3.1-flash-tts-preview
                    gemini-3.8-flash-tts
                    gemini-2.5-flash-preview-tts
Tier 2 (Seamless Unlimited Fallback): Microsoft Neural `edge-tts`
                  (`en-IN-PrabhatNeural` for English/Hinglish, `hi-IN-MadhurNeural`
                  for Hindi Devanagari), so Jarvis NEVER fails with 404/429/503.

Endpoints (loopback 127.0.0.1 only):
  GET  /health   -> model list, active models, cooldowns, fallback status
  POST /stream   -> streams audio/L16 PCM (Gemini) OR audio/mpeg MP3 (edge-tts)
  POST /shutdown -> stops server cleanly

CLI test mode:
  python jarvis_tts_server.py --test "Hello Boss!" --out test.wav --play
"""

import argparse
import asyncio
from collections import OrderedDict
import http.server
import json
import os
import re
import socketserver
import struct
import sys
import threading
import time
import urllib.parse
import wave
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
import requests

try:
    import edge_tts
except ImportError:
    edge_tts = None

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
CONFIG_PATH = BASE_DIR / "config.json"
COOLDOWN_PATH = BASE_DIR / ".tts_cooldowns.json"
IMAGE_DIR = BASE_DIR / "generated_images"
IMAGE_COOLDOWN_PATH = BASE_DIR / ".image_cooldowns.json"
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_MODELS = ["gemini-2.5-flash-image"]
IMAGE_TIMEOUT_MS = 45000

# Ordered fastest & healthiest first on Free Tier
TTS_MODELS = ["gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts"]
TTS_VOICE = "Puck"
EDGE_VOICE_EN = "en-IN-PrabhatNeural"
EDGE_VOICE_HI = "hi-IN-MadhurNeural"

DEFAULT_SAMPLE_RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit PCM
MAX_CACHE_ITEMS = 64
MAX_CACHE_BYTES = 1_500_000
GEMINI_TIMEOUT_MS = 12000

load_dotenv(dotenv_path=ENV_PATH, override=False)


def resolve_api_key(override_key: str | None = None) -> str:
    """Resolve GEMINI_API_KEY from optional override, .env/env, or config.json."""
    if override_key and override_key.strip():
        return override_key.strip()

    load_dotenv(dotenv_path=ENV_PATH, override=True)
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            cfg_key = str(cfg.get("geminiApiKey", "")).strip()
            if cfg_key:
                return cfg_key
        except Exception:
            pass
    return ""


def clean_text_for_speech(text: str) -> str:
    """Prepare assistant text for clean natural speech."""
    cleaned = re.sub(r"```[\s\S]*?```", " code block omitted ", text)
    cleaned = re.sub(r"https?://\S+", " link ", cleaned)
    cleaned = re.sub(r"[*_#`~]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def contains_devanagari(text: str) -> bool:
    return bool(re.search(r"[\u0900-\u097F]", text))


def pick_edge_voice(text: str) -> str:
    # If text contains meaningful Hindi Devanagari script, use natural Hindi neural voice
    hindi_chars = len(re.findall(r"[\u0900-\u097F]", text))
    latin_chars = len(re.findall(r"[A-Za-z]", text))
    if hindi_chars > 0 and hindi_chars >= latin_chars * 0.4:
        return EDGE_VOICE_HI
    return EDGE_VOICE_EN


def parse_sample_rate_from_mime(mime_type: str | None) -> int:
    if not mime_type:
        return DEFAULT_SAMPLE_RATE
    m = re.search(r"rate=(\d+)", mime_type, flags=re.IGNORECASE)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return DEFAULT_SAMPLE_RATE


def parse_retry_delay_seconds(error_text: str) -> float:
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", error_text, flags=re.IGNORECASE)
    if m:
        return max(30.0, float(m.group(1)))
    m2 = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s", error_text, flags=re.IGNORECASE)
    if m2:
        hrs = float(m2.group(1) or 0)
        mins = float(m2.group(2) or 0)
        secs = float(m2.group(3) or 0)
        return max(30.0, hrs * 3600 + mins * 60 + secs)
    if "PerDay" in error_text or "per day" in error_text.lower():
        return 1800.0
    return 90.0


def strip_wav_header_if_present(data: bytes) -> tuple[bytes, int | None]:
    if len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        sample_rate = None
        pos = 12
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
            chunk_start = pos + 8
            if chunk_id == b"fmt " and chunk_size >= 16 and chunk_start + 8 <= len(data):
                sample_rate = struct.unpack_from("<I", data, chunk_start + 4)[0]
            elif chunk_id == b"data":
                return data[chunk_start:], sample_rate
            pos = chunk_start + chunk_size + (chunk_size % 2)
    return data, None


def synthesize_edge_mp3(text: str) -> tuple[bytes, str]:
    """Synthesize natural neural speech via edge-tts (unlimited, no API key)."""
    if edge_tts is None:
        raise RuntimeError("edge-tts is not installed.")
    voice = pick_edge_voice(text)

    async def _run() -> bytes:
        comm = edge_tts.Communicate(text, voice=voice, rate="+4%")
        audio = bytearray()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                audio.extend(chunk["data"])
        return bytes(audio)

    data = asyncio.run(_run())
    if not data:
        raise RuntimeError("edge-tts returned empty audio.")
    return data, voice


class JarvisTTSManager:
    """
    Persistent cooldown-aware Gemini TTS manager with automatic fallback
    across Gemini TTS models and seamless unlimited edge-tts fallback.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._cached_key = ""
        self._client: genai.Client | None = None
        self._cooldowns: dict[str, float] = self._load_cooldowns()
        # key -> (audio_bytes, sample_rate, model_used, voice_used, fmt)
        self._audio_cache: OrderedDict[str, tuple[bytes, int, str, str, str]] = OrderedDict()

    def _load_cooldowns(self) -> dict[str, float]:
        if not COOLDOWN_PATH.exists():
            return {}
        try:
            raw = json.loads(COOLDOWN_PATH.read_text(encoding="utf-8"))
            now = time.time()
            return {k: float(v) for k, v in raw.items() if float(v) > now}
        except Exception:
            return {}

    def _save_cooldowns(self):
        try:
            now = time.time()
            live = {k: v for k, v in self._cooldowns.items() if v > now}
            COOLDOWN_PATH.write_text(json.dumps(live, indent=2), encoding="utf-8")
        except Exception:
            pass

    def get_client(self, api_key: str) -> genai.Client:
        with self._lock:
            if self._client is None or self._cached_key != api_key:
                self._client = genai.Client(
                    api_key=api_key,
                    http_options={
                        "api_version": "v1beta",
                        "timeout": GEMINI_TIMEOUT_MS,
                    },
                )
                self._cached_key = api_key
            return self._client

    def build_config(self) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=TTS_VOICE,
                    )
                )
            ),
        )

    def get_active_models(self) -> list[str]:
        now = time.time()
        with self._lock:
            return [m for m in TTS_MODELS if self._cooldowns.get(m, 0.0) <= now]

    def cooldown_snapshot(self) -> dict[str, int]:
        now = time.time()
        with self._lock:
            return {
                m: int(max(0, round(ts - now)))
                for m, ts in self._cooldowns.items()
                if ts > now
            }

    def _set_cooldown(self, model: str, delay_seconds: float):
        with self._lock:
            self._cooldowns[model] = time.time() + delay_seconds
            self._save_cooldowns()

    def _cache_get(self, text: str):
        key = text.lower()
        with self._lock:
            item = self._audio_cache.get(key)
            if item is not None:
                self._audio_cache.move_to_end(key)
            return item

    def _cache_put(self, text: str, audio: bytes, rate: int, model: str, voice: str, fmt: str):
        if len(audio) == 0 or len(audio) > MAX_CACHE_BYTES:
            return
        key = text.lower()
        with self._lock:
            self._audio_cache[key] = (audio, rate, model, voice, fmt)
            self._audio_cache.move_to_end(key)
            while len(self._audio_cache) > MAX_CACHE_ITEMS:
                self._audio_cache.popitem(last=False)

    def _stream_single_gemini(self, client: genai.Client, model: str, text: str):
        config = self.build_config()
        response_stream = client.models.generate_content_stream(
            model=model,
            contents=text,
            config=config,
        )

        is_first = True
        detected_rate = DEFAULT_SAMPLE_RATE
        carry = b""

        for chunk in response_stream:
            candidates = getattr(chunk, "candidates", None) or []
            for cand in candidates:
                content = getattr(cand, "content", None)
                parts = getattr(content, "parts", None) or []
                for part in parts:
                    inline = getattr(part, "inline_data", None)
                    raw = getattr(inline, "data", None) if inline else None
                    if not raw:
                        continue

                    if is_first:
                        is_first = False
                        mime = getattr(inline, "mime_type", None)
                        detected_rate = parse_sample_rate_from_mime(mime)
                        raw, wav_rate = strip_wav_header_if_present(raw)
                        if wav_rate:
                            detected_rate = wav_rate

                    if not raw:
                        continue

                    data = carry + raw
                    rem = len(data) % SAMPLE_WIDTH
                    if rem:
                        carry = data[-rem:]
                        data = data[:-rem]
                    else:
                        carry = b""

                    if data:
                        yield data, detected_rate

    def stream_audio(self, text: str, api_key: str, force_edge: bool = False):
        """
        Yields (audio_bytes, sample_rate, model_used, voice_used, fmt) where fmt is
        'pcm' (raw 16-bit mono PCM from Gemini TTS) or 'mp3' (from edge-tts fallback).
        """
        cached = self._cache_get(text)
        if cached is not None and not force_edge:
            audio, rate, model_used, voice_used, fmt = cached
            step = 4800
            for i in range(0, len(audio), step):
                yield audio[i : i + step], rate, f"{model_used} (cached)", voice_used, fmt
            return

        # Tier 1: Gemini TTS models (when API key available and not forced to fallback)
        if api_key and not force_edge:
            client = self.get_client(api_key)
            for model in self.get_active_models():
                emitted_any = False
                collected = bytearray()
                final_rate = DEFAULT_SAMPLE_RATE
                try:
                    for pcm_chunk, rate in self._stream_single_gemini(client, model, text):
                        emitted_any = True
                        final_rate = rate
                        if len(collected) <= MAX_CACHE_BYTES:
                            collected.extend(pcm_chunk)
                        yield pcm_chunk, rate, model, TTS_VOICE, "pcm"

                    if emitted_any:
                        self._cache_put(text, bytes(collected), final_rate, model, TTS_VOICE, "pcm")
                        return
                    self._set_cooldown(model, 120.0)
                except Exception as exc:
                    if emitted_any:
                        return
                    err_str = str(exc)
                    if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                        self._set_cooldown(model, parse_retry_delay_seconds(err_str))
                    elif "404" in err_str or "NOT_FOUND" in err_str:
                        self._set_cooldown(model, 21600.0)  # 6 hours
                    elif "400" in err_str or "INVALID_ARGUMENT" in err_str:
                        self._set_cooldown(model, 300.0)
                    else:
                        self._set_cooldown(model, 60.0)
                    continue

        # Tier 2: Unlimited neural edge-tts fallback (never fails with 404/429!)
        if edge_tts is not None:
            mp3_bytes, edge_voice = synthesize_edge_mp3(text)
            self._cache_put(text, mp3_bytes, DEFAULT_SAMPLE_RATE, "edge-tts-neural", edge_voice, "mp3")
            step = 8192
            for i in range(0, len(mp3_bytes), step):
                yield mp3_bytes[i : i + step], DEFAULT_SAMPLE_RATE, "edge-tts-neural", edge_voice, "mp3"
            return

        raise RuntimeError(
            "No TTS backend is currently available. Please check GEMINI_API_KEY in .env or install edge-tts."
        )


def slugify_prompt(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text.lower()).strip("_")
    return (slug[:max_len] or "image").strip("_")


def ext_from_image_mime(mime: str | None) -> str:
    m = (mime or "").lower()
    if "jpeg" in m or "jpg" in m:
        return ".jpg"
    if "webp" in m:
        return ".webp"
    return ".png"


class JarvisImageManager:
    """
    Tier 1: Official google-genai SDK image generation (gemini-nano-banana-3 ->
            gemini-3.1-flash-lite-image -> siblings) using GEMINI_API_KEY.
    Tier 2: Free fallback via Pollinations.ai when Gemini Free Tier returns
            429 RESOURCE_EXHAUSTED (limit: 0) or billing is not enabled.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._cached_key = ""
        self._client: genai.Client | None = None
        self._cooldowns: dict[str, float] = self._load_cooldowns()

    def _load_cooldowns(self) -> dict[str, float]:
        if not IMAGE_COOLDOWN_PATH.exists():
            return {}
        try:
            raw = json.loads(IMAGE_COOLDOWN_PATH.read_text(encoding="utf-8"))
            now = time.time()
            return {k: float(v) for k, v in raw.items() if float(v) > now}
        except Exception:
            return {}

    def _save_cooldowns(self):
        try:
            now = time.time()
            live = {k: v for k, v in self._cooldowns.items() if v > now}
            IMAGE_COOLDOWN_PATH.write_text(json.dumps(live, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _set_cooldown(self, model: str, seconds: float):
        with self._lock:
            self._cooldowns[model] = time.time() + seconds
            self._save_cooldowns()

    def get_active_models(self) -> list[str]:
        now = time.time()
        with self._lock:
            return [m for m in IMAGE_MODELS if self._cooldowns.get(m, 0.0) <= now]

    def get_client(self, api_key: str) -> genai.Client:
        with self._lock:
            if self._client is None or self._cached_key != api_key:
                self._client = genai.Client(
                    api_key=api_key,
                    http_options={
                        "api_version": "v1beta",
                        "timeout": IMAGE_TIMEOUT_MS,
                    },
                )
                self._cached_key = api_key
            return self._client

    def _save_image_bytes(self, prompt: str, data: bytes, mime: str) -> tuple[str, Path]:
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        ext = ext_from_image_mime(mime)
        filename = f"jarvis_{ts}_{slugify_prompt(prompt)}{ext}"
        path = IMAGE_DIR / filename
        path.write_bytes(data)
        return filename, path

    def generate(self, prompt: str, api_key: str, preferred_model: str = "") -> dict:
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Image prompt is empty.")

        gemini_note = ""
        # Tier 1: Gemini Nano Banana / Flash Image via official google-genai SDK
        if api_key:
            client = self.get_client(api_key)
            active = self.get_active_models()
            if preferred_model and preferred_model in IMAGE_MODELS and preferred_model in active:
                active = [preferred_model] + [m for m in active if m != preferred_model]

            for model in active:
                try:
                    resp = client.models.generate_content(
                        model=model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_modalities=["IMAGE"],
                        ),
                    )
                    for cand in getattr(resp, "candidates", None) or []:
                        content = getattr(cand, "content", None)
                        for part in getattr(content, "parts", None) or []:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                img_bytes = inline.data
                                mime = getattr(inline, "mime_type", None) or "image/png"
                                filename, path = self._save_image_bytes(prompt, img_bytes, mime)
                                return {
                                    "ok": True,
                                    "filename": filename,
                                    "path": str(path),
                                    "url": f"/generated_images/{filename}",
                                    "mimeType": mime,
                                    "sizeBytes": len(img_bytes),
                                    "model": model,
                                    "usedFallback": False,
                                    "prompt": prompt,
                                }
                    self._set_cooldown(model, 120.0)
                except Exception as exc:
                    err_str = str(exc)
                    if "limit: 0" in err_str:
                        # Free Tier has 0 quota for Gemini image generation until billing is enabled
                        self._set_cooldown(model, 21600.0)  # 6 hours
                        gemini_note = "Gemini image models require billing on Free Tier (limit: 0); used free fallback."
                    elif "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                        self._set_cooldown(model, parse_retry_delay_seconds(err_str))
                        gemini_note = "Gemini image quota exhausted; used free fallback."
                    elif "404" in err_str or "NOT_FOUND" in err_str:
                        self._set_cooldown(model, 21600.0)
                    else:
                        self._set_cooldown(model, 60.0)
                        gemini_note = f"Gemini image error ({err_str[:80]}); used free fallback."
                    continue
        else:
            gemini_note = "GEMINI_API_KEY not set; used free fallback."

        if not gemini_note and api_key and not self.get_active_models():
            gemini_note = "Gemini image models are in cooldown (Free Tier limit: 0); used free fallback."

        # Tier 2: Free Pollinations.ai fallback (so image generation works today without billing)
        encoded = urllib.parse.quote(prompt, safe="")
        fallback_urls = [
            f"https://image.pollinations.ai/prompt/{encoded}?model=turbo&width=768&height=768&nologo=true",
            f"https://image.pollinations.ai/prompt/{encoded}?width=512&height=512&nologo=true",
            f"https://image.pollinations.ai/prompt/{encoded}?width=768&height=768&nologo=true",
        ]
        last_fb_err = ""
        for url in fallback_urls:
            try:
                r = requests.get(url, timeout=45)
                if r.status_code == 200 and r.content and r.headers.get("Content-Type", "").startswith("image/"):
                    mime = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                    filename, path = self._save_image_bytes(prompt, r.content, mime)
                    return {
                        "ok": True,
                        "filename": filename,
                        "path": str(path),
                        "url": f"/generated_images/{filename}",
                        "mimeType": mime,
                        "sizeBytes": len(r.content),
                        "model": "pollinations-turbo",
                        "usedFallback": True,
                        "note": gemini_note,
                        "prompt": prompt,
                    }
                last_fb_err = f"HTTP {r.status_code}"
                if r.status_code == 402:
                    last_fb_err = "Free fallback limit reached (~1 image every 45s). Please wait a few seconds and try again, or enable billing on Google AI Studio for Gemini Nano Banana 3."
            except Exception as exc:
                last_fb_err = str(exc)
        raise RuntimeError(last_fb_err or "Fallback image service unavailable.")


TTS = JarvisTTSManager()
IMG = JarvisImageManager()


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(session_token: str, shutdown_event: threading.Event):
    class TTSHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: dict):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _authorized(self) -> bool:
            if not session_token:
                return True
            return self.headers.get("X-TTS-Token", "") == session_token

        def do_GET(self):
            if self.path == "/health":
                key = resolve_api_key()
                active = TTS.get_active_models()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "engine": "gemini-tts+edge-fallback",
                        "model": active[0] if active else "edge-tts-neural",
                        "models": TTS_MODELS,
                        "activeModels": active,
                        "cooldowns": TTS.cooldown_snapshot(),
                        "voice": TTS_VOICE if (key and active) else EDGE_VOICE_EN,
                        "edgeFallbackAvailable": edge_tts is not None,
                        "sampleRate": DEFAULT_SAMPLE_RATE,
                        "apiKeyConfigured": bool(key),
                        "envFilePresent": ENV_PATH.exists(),
                        "languages": ["en", "hi", "hinglish"],
                        "imageModels": IMAGE_MODELS,
                        "activeImageModels": IMG.get_active_models(),
                        "imageDir": str(IMAGE_DIR),
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            if not self._authorized():
                self._send_json(403, {"ok": False, "error": "Forbidden"})
                return

            if self.path == "/shutdown":
                self._send_json(200, {"ok": True, "message": "TTS server stopping."})
                shutdown_event.set()
                return

            if self.path == "/generate-image":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                    return

                prompt = str(data.get("prompt", "")).strip()
                if not prompt:
                    self._send_json(400, {"ok": False, "error": "Image prompt is empty."})
                    return

                api_key = resolve_api_key(data.get("apiKey"))
                preferred = str(data.get("model", "")).strip()
                try:
                    result = IMG.generate(prompt, api_key, preferred_model=preferred)
                    self._send_json(200, result)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": f"Image generation failed: {exc}"})
                return

            if self.path != "/stream":
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                return

            text = clean_text_for_speech(str(data.get("text", "")))
            if not text:
                self._send_json(400, {"ok": False, "error": "No text provided."})
                return

            api_key = resolve_api_key(data.get("apiKey"))
            force_edge = bool(data.get("forceEdge", False))

            started = False
            try:
                for chunk, sample_rate, model_used, voice_used, fmt in TTS.stream_audio(text, api_key, force_edge=force_edge):
                    if not started:
                        ctype = "audio/mpeg" if fmt == "mp3" else f"audio/L16;rate={sample_rate};channels=1"
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.send_header("X-Audio-Sample-Rate", str(sample_rate))
                        self.send_header("X-TTS-Format", fmt)
                        self.send_header("X-TTS-Model", model_used)
                        self.send_header("X-TTS-Voice", voice_used)
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        started = True

                    self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()

                if not started:
                    self._send_json(502, {"ok": False, "error": "TTS returned no audio."})
                    return

                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as exc:
                if not started:
                    self._send_json(500, {"ok": False, "error": f"TTS error: {exc}"})
                else:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass

    return TTSHandler


def run_cli_test(text: str, out_path: Path, play: bool = False, force_edge: bool = False):
    api_key = resolve_api_key()
    print(f"Testing Jarvis TTS (primary={TTS_MODELS[0]}, voice={TTS_VOICE}, edge_fallback={'ON' if edge_tts else 'OFF'})...")
    t0 = time.perf_counter()
    first_chunk_ms = None
    chunks = 0
    total_bytes = 0
    sample_rate = DEFAULT_SAMPLE_RATE
    model_used = ""
    voice_used = ""
    fmt = "pcm"
    audio_all = bytearray()

    for chunk, rate, used, v_used, f in TTS.stream_audio(clean_text_for_speech(text), api_key, force_edge=force_edge):
        if first_chunk_ms is None:
            first_chunk_ms = (time.perf_counter() - t0) * 1000.0
            model_used = used
            voice_used = v_used
            fmt = f
        sample_rate = rate
        chunks += 1
        total_bytes += len(chunk)
        audio_all.extend(chunk)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not audio_all:
        print("[ERROR] No audio received.", file=sys.stderr)
        return 1

    if fmt == "mp3":
        actual_out = out_path.with_suffix(".mp3")
        actual_out.write_bytes(bytes(audio_all))
    else:
        actual_out = out_path
        with wave.open(str(actual_out), "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(audio_all))

    print(f"SUCCESS: saved {actual_out} ({total_bytes} bytes, fmt={fmt}, model={model_used}, voice={voice_used})")
    print(f"  TTFB: {first_chunk_ms:.0f} ms | total: {elapsed_ms:.0f} ms | chunks: {chunks}")
    if play and sys.platform == "win32" and fmt == "pcm":
        import winsound
        winsound.PlaySound(str(actual_out), winsound.SND_FILENAME)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Jarvis Bulletproof TTS Streaming Service")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--token", type=str, default="")
    parser.add_argument("--test", type=str, default="", help="Synthesize test text and exit")
    parser.add_argument("--out", type=str, default="test_puck.wav", help="Output file for --test")
    parser.add_argument("--play", action="store_true", help="Play generated WAV out loud (Windows)")
    parser.add_argument("--force-edge", action="store_true", help="Test unlimited edge-tts fallback directly")
    args = parser.parse_args()

    if args.test:
        sys.exit(run_cli_test(args.test, Path(args.out), play=args.play, force_edge=args.force_edge))

    shutdown_event = threading.Event()
    server = ThreadedHTTPServer(("127.0.0.1", args.port), make_handler(args.token, shutdown_event))
    print(
        f"Jarvis TTS server online on http://127.0.0.1:{args.port} "
        f"(primary={TTS_MODELS[0]}, voice={TTS_VOICE}, edge_fallback={'ON' if edge_tts else 'OFF'})",
        flush=True,
    )

    def watch_shutdown():
        shutdown_event.wait()
        server.shutdown()

    t = threading.Thread(target=watch_shutdown, daemon=True)
    t.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# ---------------- Web app (Render / Linux) ----------------
import ast, base64, hmac, operator, secrets, zlib

GOOGLE_APPS = [{'id': 'search', 'name': 'Google Search', 'url': 'https://www.google.com', 'core': True, 'icon': 'search', 'desc': 'Web search'}, {'id': 'gmail', 'name': 'Gmail', 'url': 'https://mail.google.com', 'core': True, 'icon': 'mail', 'desc': 'Email'}, {'id': 'youtube', 'name': 'YouTube', 'url': 'https://www.youtube.com', 'core': True, 'icon': 'play', 'desc': 'Videos & channels'}, {'id': 'drive', 'name': 'Google Drive', 'url': 'https://drive.google.com', 'core': True, 'icon': 'drive', 'desc': 'Cloud storage'}, {'id': 'docs', 'name': 'Google Docs', 'url': 'https://docs.google.com', 'core': True, 'icon': 'doc', 'desc': 'Documents'}, {'id': 'sheets', 'name': 'Google Sheets', 'url': 'https://sheets.google.com', 'core': True, 'icon': 'sheet', 'desc': 'Spreadsheets'}, {'id': 'slides', 'name': 'Google Slides', 'url': 'https://slides.google.com', 'core': False, 'icon': 'slide', 'desc': 'Presentations'}, {'id': 'forms', 'name': 'Google Forms', 'url': 'https://forms.google.com', 'core': False, 'icon': 'form', 'desc': 'Surveys & forms'}, {'id': 'calendar', 'name': 'Google Calendar', 'url': 'https://calendar.google.com', 'core': True, 'icon': 'cal', 'desc': 'Schedule'}, {'id': 'meet', 'name': 'Google Meet', 'url': 'https://meet.google.com', 'core': False, 'icon': 'meet', 'desc': 'Video calls'}, {'id': 'chat', 'name': 'Google Chat', 'url': 'https://chat.google.com', 'core': False, 'icon': 'chat', 'desc': 'Messaging'}, {'id': 'maps', 'name': 'Google Maps', 'url': 'https://maps.google.com', 'core': True, 'icon': 'map', 'desc': 'Maps & navigation'}, {'id': 'earth', 'name': 'Google Earth', 'url': 'https://earth.google.com', 'core': False, 'icon': 'globe', 'desc': '3D globe'}, {'id': 'photos', 'name': 'Google Photos', 'url': 'https://photos.google.com', 'core': False, 'icon': 'photo', 'desc': 'Photo library'}, {'id': 'translate', 'name': 'Google Translate', 'url': 'https://translate.google.com', 'core': False, 'icon': 'trans', 'desc': 'Translation'}, {'id': 'keep', 'name': 'Google Keep', 'url': 'https://keep.google.com', 'core': False, 'icon': 'note', 'desc': 'Notes & lists'}, {'id': 'contacts', 'name': 'Google Contacts', 'url': 'https://contacts.google.com', 'core': False, 'icon': 'user', 'desc': 'Contacts'}, {'id': 'classroom', 'name': 'Google Classroom', 'url': 'https://classroom.google.com', 'core': False, 'icon': 'edu', 'desc': 'Classes'}, {'id': 'gemini', 'name': 'Google Gemini', 'url': 'https://gemini.google.com', 'core': False, 'icon': 'ai', 'desc': 'AI assistant'}, {'id': 'notebooklm', 'name': 'NotebookLM', 'url': 'https://notebooklm.google.com', 'core': False, 'icon': 'book', 'desc': 'Research notes'}, {'id': 'news', 'name': 'Google News', 'url': 'https://news.google.com', 'core': False, 'icon': 'news', 'desc': 'Top headlines'}, {'id': 'scholar', 'name': 'Google Scholar', 'url': 'https://scholar.google.com', 'core': False, 'icon': 'scholar', 'desc': 'Research papers'}, {'id': 'colab', 'name': 'Google Colab', 'url': 'https://colab.research.google.com', 'core': False, 'icon': 'code', 'desc': 'Python notebooks'}, {'id': 'play', 'name': 'Google Play', 'url': 'https://play.google.com', 'core': False, 'icon': 'store', 'desc': 'Apps & games'}]
CHAT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
WEB_DIR = BASE_DIR / "web"
CONFIG_PATH = BASE_DIR / "config.json"


def load_config() -> dict:
    cfg = {"assistantName": "J.A.R.V.I.S.", "userName": "Sir", "geminiModel": CHAT_MODELS[0],
           "defaultLevel": "auto", "googleEcosystemMode": "core"}
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        pass
    return cfg


def gemini_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or load_config().get("geminiApiKey") or "").strip()


LEVELS = {"nursery": "Explain simply and playfully for a young child.",
          "school": "Explain clearly for a school student with steps and examples.",
          "ias": "Answer at UPSC / IAS standard: structured and balanced.",
          "space": "Answer at space-scientist level with equations and caveats."}
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def safe_math(q: str):
    expr = re.sub(r"(?i)^(what is|calculate|solve)\s+", "", q).strip(" ?=")
    if len(expr) > 100 or not re.fullmatch(r"[\d\s.+*/()-]+", expr) or "**" in expr or not re.search(r"\d\s*[+*/-]", expr):
        return None

    def ev(n):
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        return OPS[type(n.op)](ev(n.left), ev(n.right))
    try:
        return f"{expr} = {ev(ast.parse(expr, mode='eval').body)}"
    except Exception:
        return None


def knowledge() -> list:
    try:
        return json.loads((BASE_DIR / "knowledge.json").read_text(encoding="utf-8-sig"))["entries"]
    except (OSError, ValueError, KeyError):
        return []


def answer(query: str, level: str, history: list) -> dict:
    hits = [e for e in knowledge() if any(re.search(rf"\b{re.escape(k)}\b", query, re.I) for k in e["keywords"])]
    out = {"ok": True, "level": level, "usedGemini": False, "references": []}
    error = "No GEMINI_API_KEY set."
    if gemini_key():
        client = genai.Client(api_key=gemini_key(), http_options={"api_version": "v1beta", "timeout": 30000})
        contents = [types.Content(role="model" if h.get("role") in ("model", "assistant", "jarvis") else "user",
                                  parts=[types.Part(text=str(h["text"]))])
                    for h in history[-6:] if isinstance(h, dict) and h.get("text")]
        contents.append(types.Content(role="user", parts=[types.Part(text=query)]))
        system = (f"You are J.A.R.V.I.S. {LEVELS.get(level, '')} Reply in the user's language. "
                  f"Today is {datetime.now():%d %B %Y}. Use Google Search for current facts.")
        if hits:
            system += " Reference notes: " + " ".join(e["answer"] for e in hits[:3])
        cfg = types.GenerateContentConfig(system_instruction=system, max_output_tokens=2048,
                                          tools=[types.Tool(google_search=types.GoogleSearch())])
        plain = types.GenerateContentConfig(
            system_instruction=system + " Live search is off, so say when facts may be out of date.",
            max_output_tokens=2048)
        # Search has its own quota, so retry every model without it before giving up
        for model, search in [(m, s) for s in (True, False) for m in CHAT_MODELS]:
            try:
                r = client.models.generate_content(model=model, contents=contents, config=cfg if search else plain)
                if not r.text:
                    raise RuntimeError("empty response")
                meta = r.candidates[0].grounding_metadata
                refs = [{"title": c.web.title or c.web.uri, "url": c.web.uri}
                        for c in (getattr(meta, "grounding_chunks", None) or []) if c.web][:5]
                refs += [{"title": f"Google Search: {s}", "url": "https://www.google.com/search?q=" + urllib.parse.quote_plus(s)}
                         for s in (getattr(meta, "web_search_queries", None) or [])[:3]]
                return {**out, "answer": r.text, "source": f"Gemini AI ({model}{'' if search else ', without live search'})", "usedGemini": True, "references": refs}
            except Exception as exc:
                error = f"{model}: {str(exc)[:200]}"
                print("[WARN]", error, flush=True)
    note = f"\n\n(Gemini unavailable: {error})"
    math = safe_math(query)
    if math:
        return {**out, "answer": math, "source": "Calculator"}
    if hits:
        return {**out, "answer": hits[0]["answer"] + note, "source": f"Knowledge base: {hits[0]['title']}"}
    try:
        r = requests.get("https://en.wikipedia.org/w/api.php", timeout=8, headers={"User-Agent": "Jarvis/1.0"}, params={
            "action": "query", "format": "json", "generator": "search", "gsrsearch": query,
            "gsrlimit": 1, "prop": "extracts", "exintro": 1, "explaintext": 1}).json()
        page = next(iter(r["query"]["pages"].values()))
        return {**out, "answer": page["extract"][:1200] + note, "source": f"Wikipedia ({page['title']})"}
    except Exception:
        return {**out, "answer": "I could not find an answer." + note, "source": "Jarvis"}


def icon_png(n: int) -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    rows = bytearray()
    for y in range(n):
        rows.append(0)
        for x in range(n):
            d = ((x - n / 2) ** 2 + (y - n / 2) ** 2) ** 0.5 / n
            rows += bytes((0, 229, 255) if d < 0.11 or 0.24 < d < 0.30 else (4, 9, 20))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b""))


def make_web_handler(token: str):
    Base = make_handler(token, threading.Event())
    password = os.environ.get("JARVIS_PASSWORD", "")

    class Web(Base):
        def _file(self, body: bytes, mime: str, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="Jarvis"')
            if code >= 400:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: dict, code: int = 200):
            self._file(json.dumps(data).encode(), "application/json; charset=utf-8", code)

        def _allowed(self) -> bool:
            if not password:
                if os.environ.get("RENDER"):
                    self._json({"ok": False, "error": "Set JARVIS_PASSWORD in Render's Environment tab."}, 503)
                    return False
                return True
            try:
                given = base64.b64decode(self.headers.get("Authorization", "")[6:]).split(b":", 1)[1]
            except Exception:
                given = b""
            if hmac.compare_digest(given, password.encode()):
                return True
            self._file(b"Password required", "text/plain", 401)
            return False

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                return self._json({"ok": True})
            if path in ("/icon-192.png", "/icon-512.png"):
                return self._file(icon_png(int(path[6:9])), "image/png")
            if path == "/manifest.json":
                return self._file((WEB_DIR / "manifest.json").read_bytes(), "application/manifest+json")
            if not self._allowed():
                return
            cfg, has = load_config(), bool(gemini_key())
            cfg.pop("geminiApiKey", None)
            info = {"ok": True, **cfg, "hasGeminiKey": has, "ttsModel": "gemini-3.8-flash-tts", "ttsVoice": "Puck"}
            if path == "/api/status":
                return self._json({**info, "os": "Cloud (Linux)", "computerName": "Render", "ttsServiceReady": True,
                                   "googleApps": GOOGLE_APPS, "quickFolders": [], "drives": []})
            if path == "/api/config":
                return self._json({**info, "envKeyPresent": has, "geminiKeyMasked": "********" if has else ""})
            if path == "/api/tts/health":
                return self._json({"ok": has, "voice": "Puck"})
            if path == "/api/repair":
                return self._json({"ok": True, "geminiKey": has, "knowledgeEntries": len(knowledge()),
                                   "webFiles": [p.name for p in WEB_DIR.glob("*")]})
            if path.startswith("/generated_images/"):
                file = IMAGE_DIR / Path(path).name
                if file.is_file():
                    return self._file(file.read_bytes(), "image/png" if file.suffix == ".png" else "image/jpeg")
            if path == "/sw.js":
                return self._file(b"self.addEventListener('fetch',()=>{});", "text/javascript")
            name = "index.html" if path == "/" else path.lstrip("/")
            types_ = {"index.html": "text/html", "app.js": "text/javascript", "styles.css": "text/css", "mobile.css": "text/css"}
            if name not in types_ or not (WEB_DIR / name).is_file():
                return self._json({"ok": False, "error": "Not found"}, 404)
            body = (WEB_DIR / name).read_bytes()
            if name == "index.html":
                html = body.decode("utf-8-sig").replace("{{JARVIS_SESSION_TOKEN}}", token)
                html = html.replace("</head>", '<link rel="manifest" href="/manifest.json"><meta name="theme-color" content="#040914">'
                                    '<link rel="stylesheet" href="/mobile.css"></head>')
                body = html.encode()
            self._file(body, types_[name] + "; charset=utf-8")

        def do_POST(self):
            if not self._allowed():
                return
            if not hmac.compare_digest(self.headers.get("X-Jarvis-Token", ""), token):
                return self._json({"ok": False, "error": "Please refresh Jarvis."}, 403)
            proxied = {"/api/tts/stream": "/stream", "/api/image/generate": "/generate-image"}
            if self.path in proxied:
                self.path = proxied[self.path]
                del self.headers["X-TTS-Token"]
                self.headers["X-TTS-Token"] = token
                return super().do_POST()
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1_000_000:
                    return self._json({"ok": False, "error": "Request too large."}, 413)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/ask":
                    query = str(body.get("query", "")).strip()
                    if not query:
                        return self._json({"ok": False, "error": "Query is empty."}, 400)
                    return self._json(answer(query, str(body.get("level", "auto")).lower(), body.get("history") or []))
                if self.path == "/api/config":
                    cfg = load_config()
                    for k in ("assistantName", "userName", "geminiModel", "defaultLevel", "googleEcosystemMode"):
                        if str(body.get(k) or "").strip():
                            cfg[k] = str(body[k]).strip()
                    CONFIG_PATH.write_text(json.dumps(cfg), encoding="utf-8")
                    return self._json({"ok": True, "message": "Saved. Set the API key in Render's Environment tab.",
                                       "hasGeminiKey": bool(gemini_key())})
                if self.path in ("/api/action", "/api/shutdown", "/api/repair"):
                    return self._json({"ok": True, "message": "Desktop controls are only available on the Windows version."})
                self._json({"ok": False, "error": "Not found"}, 404)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:300]}, 500)

    return Web


def serve_web():
    port = int(os.environ.get("PORT", 8765))
    print(f"Jarvis web server on 0.0.0.0:{port}", flush=True)
    ThreadedHTTPServer(("0.0.0.0", port), make_web_handler(secrets.token_urlsafe(32))).serve_forever()


if __name__ == "__main__":
    serve_web() if len(sys.argv) == 1 else main()
