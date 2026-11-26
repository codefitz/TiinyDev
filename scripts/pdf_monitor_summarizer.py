#!/usr/bin/env python3
"""
PDF Directory Monitor — Summarize & Convert to Speech via Tiiny SDK

Monitors a directory for new PDF files. When a PDF is added:
  1. Extracts its text content using PyPDF2
  2. Generates a short subject-matter summary using the Tiiny SDK
     (OpenAI-compatible API at http://openai.api.tiiny/v1)
  3. Converts the summary to speech via Tiiny's TTS endpoint
  4. Saves the MP3 audio file alongside the original PDF

Usage:
    python pdf_monitor_summarizer.py /path/to/watch

Environment Variables:
    TIINY_API_KEY      — Your Tiiny SDK API key
    TIINY_BASE_URL     — Override API base URL (default:
                         http://openai.api.tiiny/v1)
    SUMMARIZE_MODEL    — Model ID for summarization
                         (default: default)
    TTS_MODEL          — Model ID for text-to-speech
                         (default: microsoft/VibeVoice-Realtime-0.5B)
    TTS_VOICE          — Optional voice ID for TTS
                         (some TTS models require it — see --tts-voice)
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("pdf_monitor")

# ---------------------------------------------------------------------------
# Dependencies with graceful failures
# ---------------------------------------------------------------------------

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
except ImportError:
    log.error("watchdog not installed — run: pip install watchdog")
    sys.exit(1)

try:
    import PyPDF2
except ImportError:
    log.error("PyPDF2 not installed — run: pip install PyPDF2")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Tiiny SDK Client
# ---------------------------------------------------------------------------

class TiinyClient:
    """
    Communicates with the Tiiny device via the OpenAI-compatible API.

    The Tiiny SDK exposes three protocol endpoints (all sharing the same
    API key):
        OpenAI-compatible : http://openai.api.tiiny/v1
        Anthropic          : http://anthropic.api.tiiny
        Ollama             : http://ollama.api.tiiny

    This client targets the OpenAI-compatible endpoint which supports
    Text Generation, Embedding, Rerank, Image Generation, ASR, and TTS.
    """

    @staticmethod
    def _get_key_from_env() -> str:
        """Return TIINY_API_KEY from environment if set."""
        return os.environ.get("TIINY_API_KEY", "").strip()

    @staticmethod
    def _get_key_from_cli() -> Optional[str]:
        """Extract API key from 'tiiny auth key' CLI output."""
        try:
            result = subprocess.run(
                ["tiiny", "auth", "key"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                # Output starts with "API Credentials: <uuid>"
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line.startswith("API Credentials:"):
                        key = line.split(":", 1)[1].strip()
                        if key:
                            return key
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return None

    @classmethod
    def _resolve_api_key(cls) -> tuple[str, str]:
        """Resolve the API key, returning (key, source) tuple."""
        env_key = cls._get_key_from_env()
        if env_key:
            return env_key, "env"

        cli_key = cls._get_key_from_cli()
        if cli_key:
            return cli_key, "cli"

        return "", "none"

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        """
        Args:
            api_key:  Tiiny API key (read from TIINY_API_KEY env var if None).
            base_url: OpenAI-compatible base URL
                      (default: http://openai.api.tiiny/v1).
        """
        resolved_key, source = self._resolve_api_key()
        self._api_key = api_key or resolved_key
        self._base_url = (
            base_url or os.environ.get(
                "TIINY_BASE_URL", "http://openai.api.tiiny/v1"
            )
        )
        self._key_source = source

        if not self._api_key:
            log.warning(
                "No Tiiny API key found. Set TIINY_API_KEY env var "
                "or run: tiiny auth key"
            )

    @property
    def api_key(self) -> str:
        return self._api_key

    @property
    def base_url(self) -> str:
        return self._base_url

    # -- internal helpers ---------------------------------------------------

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        """Send a GET request to the Tiiny API and return the JSON body."""
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
        }
        log.debug("GET %s  params: %s", url, params)
        resp = requests.get(url, headers=headers, params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, payload: dict) -> dict:
        """Send a POST request to the Tiiny API and return the JSON body."""
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        log.debug("POST %s  payload keys: %s", url, list(payload.keys()))
        resp = requests.post(url, json=payload, headers=headers, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def _post_audio(self, path: str, payload: dict) -> bytes:
        """Send a POST request and return raw audio bytes (for TTS)."""
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        log.debug("POST %s  payload keys: %s", url, list(payload.keys()))
        resp = requests.post(url, json=payload, headers=headers, timeout=120)
        resp.raise_for_status()
        return resp.content  # raw bytes (e.g. MP3)

    # -- text generation (summarization) ------------------------------------

    def summarize(
        self,
        text: str,
        model: str = "default",
        max_tokens: int = 300,
        temperature: float = 0.3,
    ) -> str:
        """Generate a short summary of the given text."""
        # Truncate to stay within context windows (keep ~4000 chars safe)
        truncated = self._truncate(text, max_chars=4000)

        messages = [
            {
                "role": "system",
                "content": (
                    "You are a document summarizer. Provide a concise "
                    "3–5 sentence summary of the subject matter. Focus on "
                    "main topics, key points, and the overall theme. If the "
                    "content is unclear or too short, state that clearly."
                ),
            },
            {
                "role": "user",
                "content": f"Summarize the following document:\n\n{truncated}",
            },
        ]

        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        body = self._post("/chat/completions", payload)
        return body["choices"][0]["message"]["content"].strip()

    # -- text-to-speech -----------------------------------------------------

    def text_to_speech(
        self,
        text: str,
        model: str = "default",
        voice: Optional[str] = None,
        output_format: str = "mp3",
        response_format: Optional[str] = None,
        ref_audio: Optional[str] = None,
        ref_text: Optional[str] = None,
    ) -> bytes:
        """Convert text to speech audio and return raw bytes.

        Uses the Tiiny device's TTS endpoint (POST /v1/audio/speech).

        Supported models:
            microsoft/VibeVoice-Realtime-0.5B — 61 preset voices,
                English, multilingual, fast. Use --voice to pick one.
                Examples: en-Emma_woman, en-Grace_woman, en-Davis_man,
                          en-Breeze_woman, fr-Spk1_woman, jp-Spk0_man
            microsoft/VibeVoice-1.5B — clone-only. Pass --ref-audio
                and --ref-text instead of --voice.
            hexgrad/Kokoro-82M — 42 preset voices (af_alloy, bf_emma, etc.)
            Supertone/supertonic-3 — 10 preset voices (F1–F5, M1–M5)
            Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice — 9 preset voices
                (aiden, dylan, vivian, serena, etc.)
        """
        payload: dict = {
            "model": model,
            "input": text,
            "response_format": response_format or output_format,
        }
        if voice is not None:
            payload["voice"] = voice
        if ref_audio is not None:
            payload["ref_audio"] = ref_audio
        if ref_text is not None:
            payload["ref_text"] = ref_text

        raw = self._post_audio("/audio/speech", payload)
        return raw

    # -- model listing ------------------------------------------------------

    def list_models(self) -> list[dict]:
        """Return a list of downloaded/available models on the Tiiny device."""
        body = self._get("/models")
        return body.get("data", [])

    # -- internal helpers ---------------------------------------------------

    @staticmethod
    def _truncate(text: str, max_chars: int = 4000) -> str:
        """Truncate text, breaking at a word boundary."""
        if len(text) <= max_chars:
            return text
        cut = text[:max_chars].rfind(" ", max_chars - 50, max_chars)
        if cut == -1:
            cut = max_chars
        return text[:cut] + "..."

    def __repr__(self) -> str:
        return f"TiinyClient(base_url={self._base_url!r})"


# ---------------------------------------------------------------------------
# Text Processor (PDF → text)
# ---------------------------------------------------------------------------

class PDFProcessor:
    """Extracts text from a PDF file using PyPDF2."""

    def __init__(self, max_pages: int = 50):
        self.max_pages = max_pages

    def extract_text(self, filepath: str) -> str:
        """Read all text from a PDF file."""
        parts: list[str] = []
        try:
            with open(filepath, "rb") as fh:
                reader = PyPDF2.PdfReader(fh)
                for i in range(min(len(reader.pages), self.max_pages)):
                    page_text = reader.pages[i].extract_text()
                    if page_text:
                        parts.append(page_text)
        except Exception as exc:
            log.error("Failed to extract text from %s: %s", filepath, exc)
            return ""
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# Audio Writer (bytes → MP3 file)
# ---------------------------------------------------------------------------

class AudioWriter:
    """Writes raw audio bytes to a file."""

    def write(self, raw_bytes: bytes, output_path: str) -> str:
        with open(output_path, "wb") as fh:
            fh.write(raw_bytes)
        log.info("Audio saved: %s (%d bytes)", output_path, len(raw_bytes))
        return output_path


# ---------------------------------------------------------------------------
# Directory Monitor & Orchestrator
# ---------------------------------------------------------------------------

class PDFMonitorHandler(FileSystemEventHandler):
    """Watches for new PDFs, summarizes them via Tiiny, and creates audio."""

    def __init__(
        self,
        watch_dir: str,
        client: TiinyClient,
        audio_writer: AudioWriter,
        processor: PDFProcessor,
        summarize_model: str = "default",
        tts_model: str = "microsoft/VibeVoice-Realtime-0.5B",
        tts_voice: Optional[str] = None,
        debounce_seconds: float = 2.0,
    ):
        self.watch_dir = Path(watch_dir).resolve()
        self.client = client
        self.audio_writer = audio_writer
        self.processor = processor
        self.summarize_model = summarize_model
        self.tts_model = tts_model
        self.tts_voice = tts_voice
        self.debounce_seconds = debounce_seconds
        self._processed: set[str] = set()
        self._pending: dict[str, float] = {}

    def on_created(self, event) -> None:
        """Handle filesystem create events from watchdog."""
        if getattr(event, "is_directory", False):
            return
        src = getattr(event, "src_path", "")
        if not src.lower().endswith(".pdf"):
            return
        self._handle_pdf(src)

    def _handle_pdf(self, filepath: str) -> None:
        filepath = Path(filepath).resolve()
        str_path = str(filepath)

        if str_path in self._processed:
            return

        if str_path in self._pending:
            elapsed = time.time() - self._pending[str_path]
            if elapsed < self.debounce_seconds:
                return
        self._pending[str_path] = time.time()
        log.info("New PDF detected (debouncing): %s", str_path)

        try:
            self._process_file(filepath)
        except Exception as exc:
            log.error("Error processing %s: %s", filepath, exc, exc_info=True)

    def _process_file(self, filepath: Path) -> None:
        """Pipeline: extract → summarize → speech → save."""
        log.info("=== Processing PDF: %s ===", filepath)

        # Step 1 — extract text
        text = self.processor.extract_text(str(filepath))
        if not text or len(text.strip()) < 10:
            log.warning(
                "PDF %s appears empty or unreadable — skipping", filepath
            )
            self._processed.add(str(filepath))
            return

        log.info("Extracted ~%d characters of text", len(text))

        # Step 2 — summarize via Tiiny
        summary = self.client.summarize(
            text, model=self.summarize_model
        )
        log.info(
            "Summary generated (%d chars): %s",
            len(summary),
            summary[:120],
        )

        # Step 3 — TTS via Tiiny
        basename = filepath.stem
        audio_path = str(filepath.with_name(f"{basename}.mp3"))

        try:
            raw_audio = self.client.text_to_speech(
                summary,
                model=self.tts_model,
                voice=self.tts_voice,
            )
        except Exception as exc:
            log.error(
                "TTS failed for %s: %s  (ensure '%s' is loaded on the Tiiny device)",
                basename, exc, self.tts_model,
            )
            if "microsoft/VibeVoice-1.5B" in self.tts_model:
                log.info(
                    "Tip: VibeVoice-1.5B is clone-only — use "
                    "--ref-audio and --ref-text for voice cloning, "
                    "or switch to VibeVoice-Realtime-0.5B for preset voices."
                )
            else:
                log.info(
                    "Tip: open the Tiiny web UI and download the model "
                    "(e.g. microsoft/VibeVoice-Realtime-0.5B) to enable audio."
                )
            self._processed.add(str(filepath))
            return

        # Step 4 — write audio to disk
        try:
            self.audio_writer.write(raw_audio, audio_path)
        except Exception as exc:
            log.error("Failed to write audio for %s: %s", basename, exc)
            self._processed.add(str(filepath))
            return

        log.info("=== Finished: %s ===", filepath)
        self._processed.add(str(filepath))

        # Keep the pending dict bounded
        if len(self._pending) > 500:
            self._pending.clear()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Monitor a directory for new PDFs, summarize each with the "
            "Tiiny SDK, and convert the summary to speech audio."
        ),
    )
    parser.add_argument(
        "watch_dir",
        nargs="?",
        default=None,
        help=(
            "Directory to monitor for new PDF files. "
            "Overrides the WATCH_DIR env var."
        ),
    )
    parser.add_argument(
        "--summarize-model",
        default=None,
        help=(
            "Tiiny model ID to use for summarization. "
            "Overrides SUMMARIZE_MODEL env var. "
            "Default: use device default (e.g. default)."
        ),
    )
    parser.add_argument(
        "--tts-model",
        default=None,
        help=(
            "Tiiny model ID to use for text-to-speech.\n"
            "Overrides TTS_MODEL env var. Default: use device default.\n\n"
            "Recommended:\n"
            "  microsoft/VibeVoice-Realtime-0.5B — fast, 61 preset voices\n"
            "  microsoft/VibeVoice-1.5B — clone-only, higher quality\n\n"
            "Other options:\n"
            "  hexgrad/Kokoro-82M — 42 preset voices\n"
            "  Supertone/supertonic-3 — 10 preset voices\n"
            "  Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice — 9 preset voices\n"
            "  Qwen/Qwen3-TTS-12Hz-1.7B-Base — clone-only\n"
        ),
    )
    parser.add_argument(
        "--tts-voice",
        default=None,
        help=(
            "Voice ID for the TTS model. Overrides TTS_VOICE env var.\n\n"
            "For microsoft/VibeVoice-Realtime-0.5B (61 voices):\n"
            "  English: en-Emma_woman, en-Grace_woman, en-Davis_man,\n"
            "           en-Clarissa_woman, en-Breeze_woman, en-Carter_man\n"
            "  Other:   fr-Spk1_woman, jp-Spk0_man, de-Spk0_man\n"
            "For hexgrad/Kokoro-82M (42 voices):\n"
            "  af_alloy, af_bella, bf_emma, bm_george, af_sarah...\n"
            "For Supertone/supertonic-3 (10 voices):\n"
            "  F1, F2, F3, F4, F5, M1, M2, M3, M4, M5\n"
            "For Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice (9 voices):\n"
            "  aiden, dylan, eric, ono_ann, ryan, serena, sohee,\n"
            "  uncle_fu, vivian\n"
            "For microsoft/VibeVoice-1.5B: uses voice cloning (--ref-audio\n"
            "  and --ref-text) instead of preset voices."
        ),
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=(
            "Tiiny OpenAI-compatible API base URL. "
            "Overrides TIINY_BASE_URL env var. "
            "Default: http://openai.api.tiiny/v1"
        ),
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List available models on the Tiiny device and exit.",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # --- Resolve configuration (CLI > env > defaults) ----------------------

    watch_dir = args.watch_dir or os.environ.get(
        "WATCH_DIR", str(Path.home() / "pdf_inbox")
    )
    watch_dir = str(Path(watch_dir).resolve())
    Path(watch_dir).mkdir(parents=True, exist_ok=True)

    summarize_model = args.summarize_model or os.environ.get(
        "SUMMARIZE_MODEL", "default"
    )
    tts_model = args.tts_model or os.environ.get(
        "TTS_MODEL", "microsoft/VibeVoice-Realtime-0.5B"
    )
    tts_voice = args.tts_voice or os.environ.get("TTS_VOICE")

    log.info("Watch directory  : %s", watch_dir)
    log.info("Summarize model  : %s", summarize_model)
    log.info("TTS model        : %s", tts_model)
    if tts_voice:
        log.info("TTS voice        : %s", tts_voice)

    # --- Initialize Tiiny client -----------------------------------------

    client = TiinyClient()

    key = client.api_key
    if key:
        display = key[:8] + "..." + key[-4:] if len(key) > 12 else "***"
        log.info(
            "Tiiny API key    : %s  (source: %s)",
            display,
            client._key_source,
        )
    else:
        log.warning("Tiiny API key    : NOT FOUND — set TIINY_API_KEY env or run 'tiiny auth key'")

    # Quick health check — try listing models
    try:
        models = client.list_models()
        n = len(models) if isinstance(models, list) else 0
        log.info("Connected to Tiiny — %d model(s) available", n)
    except Exception as exc:
        log.warning(
            "Could not list models (device may be offline). "
            "Continuing anyway — the first API call will confirm: %s",
            exc,
        )

    # --- --list-models shortcut ------------------------------------------

    if args.list_models:
        try:
            models = client.list_models()
            if isinstance(models, dict) and "data" in models:
                models = models["data"]
            for m in models:
                name = m.get("name", "?")
                model_id = m.get("model_id", m.get("id", "?"))
                mtype = m.get("type", m.get("model_type", "?"))
                print(f"  {name:40s} {model_id:50s} {mtype}")
            sys.exit(0)
        except Exception as exc:
            log.error("Failed to list models: %s", exc)
            sys.exit(1)

    # --- Set up monitor --------------------------------------------------

    processor = PDFProcessor(max_pages=50)
    audio_writer = AudioWriter()

    handler = PDFMonitorHandler(
        watch_dir=watch_dir,
        client=client,
        audio_writer=audio_writer,
        processor=processor,
        summarize_model=summarize_model,
        tts_model=tts_model,
        tts_voice=tts_voice,
    )

    observer = Observer()
    observer.schedule(handler, watch_dir, recursive=False)
    observer.start()

    log.info("Monitor started. Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Shutting down observer...")
        observer.stop()
    observer.join()
    log.info("Monitor stopped.")


if __name__ == "__main__":
    main()
