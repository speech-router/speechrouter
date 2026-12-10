"""Gemini Transcribe batch (`gemini-transcribe-1`, Interactions API).

Doc-sourced and NOT live-verified (docs/providers/gemini.md, "Transcribe 1
batch"). The flow is upload, create, poll, parse:

1. Files API resumable upload (`start`, then `upload, finalize`) yields a
   `uri`. Files expire after 48 h; the adapter deletes its own anyway.
2. `POST /v1beta/interactions` with `background: true`, so audio of any
   length (up to 8 h) takes the same path.
3. `GET /v1beta/interactions/{id}` until `status` settles.
4. The text lives at `steps[].content[].text` with `word_info` annotations.
   `output_text` is an SDK helper, not a REST field.

The default request is verbatim with word timestamps. Smart mode cannot
combine with timestamps or diarization, so asking for both is refused up
front instead of being sent to a 400. Diarization is limited upstream to
15 minutes of audio and 8 speakers; the adapter cannot see the duration, so
that limit surfaces as the vendor's own 4xx.
"""

import asyncio
import contextlib
import re

import httpx

from ...config import Settings
from ...logging import logger
from ...protocol import Transcript, Word
from ..base import Capabilities, ProviderStreamError, STTBatchProvider, STTConfig
from ..registry import ProviderNotConfigured, register_stt_batch
from .adapter import MAX_CUSTOM_VOCABULARY, language_codes

API_BASE = "https://generativelanguage.googleapis.com"

REQUEST_TIMEOUT = 600.0  # one HTTP call; the upload of a long recording dominates
POLL_START = 1.0
POLL_MAX = 5.0
POLL_TIMEOUT = 7200.0  # whole interaction; an 8-hour recording must fit
FILE_ACTIVE_TIMEOUT = 120.0

# Body keys the adapter owns. `store` stays on because background results are
# fetched back out of the store.
RESERVED_BODY_KEYS = frozenset({"model", "input", "background", "store"})
# provider_params routed into generation_config.transcription_config. These
# are the same camelCase names the live adapter takes, so one dict serves both.
TRANSCRIPTION_KEYS = frozenset({"mode", "languageCodes", "customVocabulary", "sourceText"})

SUPPORTED_MIME = frozenset({
    "audio/wav", "audio/mp3", "audio/aiff", "audio/aac", "audio/ogg", "audio/flac",
    "audio/mpeg", "audio/m4a", "audio/opus", "audio/webm",
})
_MIME_ALIASES = {
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
    "audio/x-aiff": "audio/aiff", "audio/x-flac": "audio/flac",
    "audio/mp4": "audio/m4a", "audio/x-m4a": "audio/m4a",
}

CAPABILITIES = Capabilities(
    batch=True,
    word_timestamps=True,
    diarization=True,
    keyterms=True,
    keyterms_max=MAX_CUSTOM_VOCABULARY,
    languages=frozenset({"auto"}),
)


def vendor_mime(content_type: str, sample_rate: int) -> str:
    base = content_type.split(";")[0].strip().lower()
    if base == "audio/l16":
        return f"audio/l16;rate={sample_rate}"  # raw PCM names its rate in the type
    mime = _MIME_ALIASES.get(base, base)
    if mime not in SUPPORTED_MIME:
        raise ProviderStreamError(
            f"gemini batch does not accept '{content_type}'",
            recoverable=False,
            provider="gemini",
        )
    return mime


def transcription_mode(config: STTConfig) -> str | dict:
    params = config.provider_params
    mode = str(params.get("mode", "VERBATIM")).upper()
    if mode == "SMART":
        if config.diarization:
            raise ProviderStreamError(
                "gemini SMART mode cannot be combined with diarization",
                recoverable=False,
                provider="gemini",
            )
        source_text = params.get("sourceText")
        return {"type": "smart", "source_text": source_text} if source_text else "smart"
    if mode != "VERBATIM":
        raise ProviderStreamError(
            f"gemini mode must be VERBATIM or SMART (got '{params.get('mode')}')",
            recoverable=False,
            provider="gemini",
        )
    verbatim: dict = {"type": "verbatim", "timestamp_granularities": ["word"]}
    if config.diarization:
        verbatim["diarization_mode"] = "speaker"
    return verbatim


def build_transcription_config(config: STTConfig) -> dict:
    params = config.provider_params
    transcription: dict = {
        "language_codes": params.get("languageCodes", language_codes(config)),
        "mode": transcription_mode(config),
    }
    vocabulary = params.get("customVocabulary", list(config.keyterms))
    if vocabulary:
        transcription["custom_vocabulary"] = list(vocabulary)[:MAX_CUSTOM_VOCABULARY]
    return transcription


def _merge(target: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


def build_request(config: STTConfig, uri: str, mime_type: str) -> dict:
    """The POST /v1beta/interactions body. Pure, so fixture tests need no HTTP."""
    body: dict = {
        "model": config.model,
        "input": [{"type": "audio", "uri": uri, "mime_type": mime_type}],
        "generation_config": {"transcription_config": build_transcription_config(config)},
        "background": True,
    }
    extra = {}
    for key, value in config.provider_params.items():
        if key in TRANSCRIPTION_KEYS:
            continue
        if key in RESERVED_BODY_KEYS:
            logger.warning(
                "gemini provider_params key is owned by the adapter; ignored",
                extra={"provider": "gemini", "param": key},
            )
            continue
        extra[key] = value
    _merge(body, extra)
    return body


def _seconds(offset) -> float | None:
    """`"0.100s"` is how the API spells a duration."""
    try:
        return float(str(offset).removesuffix("s"))
    except ValueError:
        return None


def _speaker(label) -> int | None:
    found = re.search(r"(\d+)$", str(label or ""))
    return int(found.group(1)) if found else None


def parse_response(payload: dict, include_raw: bool = False) -> Transcript:
    steps = payload.get("steps")
    if steps is None:
        raise ProviderStreamError(
            "gemini batch completed without steps",
            recoverable=False,
            provider="gemini",
            code="no_steps",
        )
    texts: list[str] = []
    words: list[Word] = []
    lang: str | None = None
    for step in steps:
        if step.get("type") != "model_output":
            continue
        for block in step.get("content") or []:
            if block.get("type") != "text":
                continue
            texts.append(block.get("text") or "")
            for note in block.get("annotations") or []:
                if note.get("type") != "word_info":
                    continue
                lang = lang or note.get("language_code")
                start, end = _seconds(note.get("start_offset")), _seconds(note.get("end_offset"))
                if start is None or end is None:
                    continue  # smart mode and plain verbatim carry text only
                words.append(
                    Word(w=note.get("text") or "", start=start, end=end,
                         speaker=_speaker(note.get("speaker")))
                )
    return Transcript(
        type="transcript",
        is_final=True,
        text="".join(texts),
        words=words or None,
        start=words[0].start if words else None,
        end=words[-1].end if words else None,
        lang=lang,
        provider_raw=payload if include_raw else None,
    )


@register_stt_batch("gemini", capabilities=CAPABILITIES)
def build(settings: Settings) -> "GeminiBatch":
    if not settings.gemini_api_key:
        raise ProviderNotConfigured("gemini")
    return GeminiBatch(settings.gemini_api_key)


class GeminiBatch(STTBatchProvider):
    name = "gemini"
    capabilities = CAPABILITIES

    def __init__(self, api_key: str, base_url: str = API_BASE):
        self._api_key = api_key
        self._base = base_url

    def _redact(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def _check(self, response: httpx.Response, what: str) -> httpx.Response:
        if response.status_code != 200:
            raise ProviderStreamError(
                f"gemini {what} {response.status_code}: {self._redact(response.text[:300])}",
                # 429 backs off and retries, 5xx is the backend; everything
                # else rejects the request itself and would repeat exactly.
                recoverable=response.status_code >= 500 or response.status_code == 429,
                provider=self.name,
                code=str(response.status_code),
            )
        return response

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._api_key}

    async def transcribe(self, audio: bytes, content_type: str, config: STTConfig) -> Transcript:
        mime = vendor_mime(content_type, config.sample_rate)
        build_transcription_config(config)  # refuse a bad mode before uploading anything
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                return await self._run(client, audio, mime, config)
        except httpx.TimeoutException as exc:
            raise ProviderStreamError(
                "gemini batch timed out", recoverable=True, provider=self.name, code="timeout"
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderStreamError(
                f"gemini batch request failed: {self._redact(str(exc))}",
                recoverable=True,
                provider=self.name,
            ) from exc

    async def _run(
        self, client: httpx.AsyncClient, audio: bytes, mime: str, config: STTConfig
    ) -> Transcript:
        file = await self._upload(client, audio, mime)
        interaction_id = ""
        settled = False
        try:
            await self._await_active(client, file)
            created = self._check(
                await client.post(
                    f"{self._base}/v1beta/interactions",
                    headers=self._headers(),
                    json=build_request(config, file["uri"], mime),
                ),
                "interaction create",
            ).json()
            # The documented example id is "interactions/<id>"; the paths want the bare id.
            interaction_id = str(created.get("id", "")).removeprefix("interactions/")
            interaction = await self._poll(client, created, interaction_id)
            settled = True
            return parse_response(interaction, config.include_raw)
        finally:
            # Best effort: the vendor expires files after 48 h and
            # interactions run to completion on their own.
            with contextlib.suppress(Exception):
                if interaction_id and not settled:
                    await client.post(
                        f"{self._base}/v1beta/interactions/{interaction_id}/cancel",
                        headers=self._headers(),
                    )
            with contextlib.suppress(Exception):
                await client.delete(
                    f"{self._base}/v1beta/{file['name']}", headers=self._headers()
                )

    async def _upload(self, client: httpx.AsyncClient, audio: bytes, mime: str) -> dict:
        started = await client.post(
            f"{self._base}/upload/v1beta/files",
            headers={
                **self._headers(),
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(len(audio)),
                "X-Goog-Upload-Header-Content-Type": mime,
            },
            json={"file": {"display_name": "speechrouter-audio"}},
        )
        self._check(started, "upload start")
        upload_url = started.headers.get("x-goog-upload-url")
        if not upload_url:
            raise ProviderStreamError(
                "gemini upload start returned no upload url",
                recoverable=True,
                provider=self.name,
            )
        finished = await client.post(
            upload_url,
            headers={"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"},
            content=audio,
        )
        return self._check(finished, "upload").json()["file"]

    async def _await_active(self, client: httpx.AsyncClient, file: dict) -> None:
        """Audio normally arrives ACTIVE; PROCESSING files cannot be used yet."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + FILE_ACTIVE_TIMEOUT
        while file.get("state") == "PROCESSING":
            if loop.time() > deadline:
                raise ProviderStreamError(
                    "gemini file stayed in PROCESSING", recoverable=True, provider=self.name,
                    code="timeout",
                )
            await asyncio.sleep(POLL_START)
            file = self._check(
                await client.get(f"{self._base}/v1beta/{file['name']}", headers=self._headers()),
                "file status",
            ).json()
        if file.get("state") == "FAILED":
            raise ProviderStreamError(
                "gemini rejected the uploaded audio", recoverable=False, provider=self.name
            )

    async def _poll(
        self, client: httpx.AsyncClient, interaction: dict, interaction_id: str
    ) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + POLL_TIMEOUT
        delay = POLL_START
        while True:
            status = interaction.get("status")
            if status == "completed":
                return interaction
            if status != "in_progress":
                raise self._unsettled(interaction)
            if loop.time() > deadline:
                raise ProviderStreamError(
                    "gemini batch interaction did not finish in time",
                    recoverable=True,
                    provider=self.name,
                    code="timeout",
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, POLL_MAX)
            interaction = self._check(
                await client.get(
                    f"{self._base}/v1beta/interactions/{interaction_id}",
                    headers=self._headers(),
                ),
                "interaction poll",
            ).json()

    def _unsettled(self, interaction: dict) -> ProviderStreamError:
        status = interaction.get("status")
        errors = interaction.get("errors") or [{}]
        message = self._redact(str(errors[0].get("message") or "no detail"))
        code = str(errors[0].get("code") or status)
        # `failed` is the backend's own verdict and may clear on retry; a
        # request the API judged invalid reports a 4xx-style code.
        rejected = code.startswith("4") and code != "429"
        return ProviderStreamError(
            f"gemini batch interaction {status}: {message}",
            recoverable=status in {"failed", "cancelled"} and not rejected,
            provider=self.name,
            code=code,
        )
