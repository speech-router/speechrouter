"""Gemini Transcribe batch fixtures. The wire shapes come from the vendor docs
(docs/providers/gemini.md), not from a live capture; no key was available."""

import asyncio
import json

import httpx
import pytest

from speechrouter_gateway.providers.base import ProviderStreamError, STTConfig
from speechrouter_gateway.providers.gemini import batch
from speechrouter_gateway.providers.gemini.batch import (
    GeminiBatch,
    build_request,
    parse_response,
    vendor_mime,
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient

MODEL = "gemini-transcribe-1"
FILE = {"name": "files/abc", "uri": "https://generativelanguage.googleapis.com/v1beta/files/abc",
        "state": "ACTIVE", "mimeType": "audio/wav"}


def _config(**kw) -> STTConfig:
    base = {"model": MODEL, "encoding": "linear16", "sample_rate": 16000}
    return STTConfig(**{**base, **kw})


def _word(text, start, end, speaker="spk:0", lang="en"):
    return {"type": "word_info", "text": text, "speaker": speaker, "language_code": lang,
            "start_offset": f"{start}s", "end_offset": f"{end}s"}


def _interaction(text="Hello world", annotations=(), status="completed", **extra):
    return {
        "id": "interactions/i1", "status": status,
        "steps": [{"id": "s1", "type": "model_output",
                   "content": [{"type": "text", "text": text, "annotations": list(annotations)}]}],
        **extra,
    }


# --------------------------------------------------------------------- request


def test_default_request_is_verbatim_with_word_timestamps():
    body = build_request(_config(), FILE["uri"], "audio/wav")
    assert body["model"] == MODEL
    assert body["input"] == [{"type": "audio", "uri": FILE["uri"], "mime_type": "audio/wav"}]
    assert body["background"] is True
    assert body["generation_config"]["transcription_config"] == {
        "language_codes": [],
        "mode": {"type": "verbatim", "timestamp_granularities": ["word"]},
    }


def test_diarization_adds_speaker_mode_to_verbatim():
    mode = build_request(_config(diarization=True), "u", "audio/wav")["generation_config"][
        "transcription_config"]["mode"]
    assert mode == {"type": "verbatim", "timestamp_granularities": ["word"],
                    "diarization_mode": "speaker"}


def test_language_and_keyterms_map_to_the_vendor_fields():
    tc = build_request(_config(language="en-US", keyterms=("Kubernetes", "BigQuery")),
                       "u", "audio/wav")["generation_config"]["transcription_config"]
    assert tc["language_codes"] == ["en-US"]
    assert tc["custom_vocabulary"] == ["Kubernetes", "BigQuery"]
    auto = build_request(_config(language="auto"), "u", "audio/wav")["generation_config"][
        "transcription_config"]
    assert auto["language_codes"] == [] and "custom_vocabulary" not in auto


def test_custom_vocabulary_is_capped_at_the_vendor_limit():
    terms = tuple(f"t{i}" for i in range(1100))
    tc = build_request(_config(keyterms=terms), "u", "audio/wav")["generation_config"][
        "transcription_config"]
    assert len(tc["custom_vocabulary"]) == 1000


def test_smart_mode_is_a_bare_string_and_drops_timestamps():
    tc = build_request(_config(provider_params={"mode": "smart"}), "u", "audio/wav")[
        "generation_config"]["transcription_config"]
    assert tc["mode"] == "smart"


def test_smart_source_text_uses_the_object_form():
    tc = build_request(
        _config(provider_params={"mode": "SMART", "sourceText": "Dr. Okonkwo"}), "u", "audio/wav"
    )["generation_config"]["transcription_config"]
    assert tc["mode"] == {"type": "smart", "source_text": "Dr. Okonkwo"}


def test_smart_with_diarization_is_refused_before_anything_is_sent():
    with pytest.raises(ProviderStreamError) as exc:
        build_request(_config(diarization=True, provider_params={"mode": "SMART"}), "u", "a/b")
    assert exc.value.recoverable is False


def test_unknown_mode_is_refused():
    with pytest.raises(ProviderStreamError):
        build_request(_config(provider_params={"mode": "FAST"}), "u", "audio/wav")


def test_provider_params_pass_through_but_adapter_keys_are_reserved():
    body = build_request(
        _config(provider_params={
            "generation_config": {"max_output_tokens": 9000},
            "model": "other", "background": False, "store": False, "input": [],
            "languageCodes": ["fr-FR", "en-US"],
        }),
        "u", "audio/wav",
    )
    assert body["model"] == MODEL and body["background"] is True
    assert "store" not in body and body["input"][0]["uri"] == "u"
    assert body["generation_config"]["max_output_tokens"] == 9000
    tc = body["generation_config"]["transcription_config"]
    assert tc["language_codes"] == ["fr-FR", "en-US"]  # merged, not replaced


@pytest.mark.parametrize(("sent", "expected"), [
    ("audio/wav", "audio/wav"), ("audio/x-wav", "audio/wav"), ("audio/mp4", "audio/m4a"),
    ("Audio/MPEG; charset=x", "audio/mpeg"), ("audio/L16;rate=48000", "audio/l16;rate=8000"),
])
def test_content_types_map_to_the_documented_mime_types(sent, expected):
    assert vendor_mime(sent, 8000) == expected


def test_unsupported_content_type_is_refused():
    with pytest.raises(ProviderStreamError) as exc:
        vendor_mime("video/mp4", 16000)
    assert exc.value.recoverable is False


# -------------------------------------------------------------------- response


def test_words_speakers_and_offsets_are_parsed():
    payload = _interaction("Hi there", [
        _word("Hi", 0.1, 0.4, "spk:0"), _word("there", 0.5, 1.25, "spk:1", "fr")])
    t = parse_response(payload)
    assert t.text == "Hi there" and t.is_final
    assert [(w.w, w.start, w.end, w.speaker) for w in t.words] == [
        ("Hi", 0.1, 0.4, 0), ("there", 0.5, 1.25, 1)]
    assert (t.start, t.end, t.lang) == (0.1, 1.25, "en")


def test_text_only_annotations_yield_no_words():
    """Smart mode and plain verbatim annotate segments without offsets."""
    segment = {"type": "word_info", "text": "Hello world", "language_code": "en"}
    t = parse_response(_interaction(annotations=[segment]))
    assert t.words is None and t.start is None and t.end is None and t.lang == "en"


def test_empty_steps_are_an_empty_transcript_but_missing_steps_are_an_error():
    assert parse_response({"status": "completed", "steps": []}).text == ""
    with pytest.raises(ProviderStreamError):
        parse_response({"status": "completed"})


def test_include_raw_attaches_the_interaction():
    payload = _interaction()
    assert parse_response(payload, True).provider_raw == payload
    assert parse_response(payload).provider_raw is None


# ------------------------------------------------------------------------ HTTP


class FakeGoogle:
    """Just enough of the Files and Interactions endpoints to drive transcribe()."""

    def __init__(self, *, polls=(), create=None, file=FILE, fail=None, raises=None):
        self.raises = raises
        self.polls = list(polls)
        self.create = create if create is not None else _interaction(status="in_progress")
        self.file = file
        self.fail = fail or {}
        self.calls: list[tuple[str, str]] = []
        self.bodies: dict[str, bytes] = {}
        self.headers: dict[str, httpx.Headers] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.raises:
            raise self.raises
        route = f"{request.method} {request.url.path}"
        self.calls.append((request.method, request.url.path))
        self.bodies[route] = request.read()
        self.headers[route] = request.headers
        if route in self.fail:
            return self.fail[route]
        match route:
            case "POST /upload/v1beta/files":
                return httpx.Response(200, headers={
                    "x-goog-upload-url": "https://upload.example/session/1"})
            case "POST /session/1":
                return httpx.Response(200, json={"file": self.file})
            case "GET /v1beta/files/abc":
                return httpx.Response(200, json={**FILE, "state": "ACTIVE"})
            case "POST /v1beta/interactions":
                return httpx.Response(200, json=self.create)
            case "GET /v1beta/interactions/i1":
                return httpx.Response(200, json=self.polls.pop(0))
            case "DELETE /v1beta/files/abc" | "POST /v1beta/interactions/i1/cancel":
                return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"message": f"unrouted {route}"}})


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(batch, "POLL_START", 0.0)
    monkeypatch.setattr(batch, "POLL_MAX", 0.0)

    def install(fake: FakeGoogle) -> FakeGoogle:
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(fake), **kw),
        )
        return fake

    return install


def _run(config=None, audio=b"RIFF....", content_type="audio/wav"):
    return asyncio.run(GeminiBatch("sekrit").transcribe(audio, content_type, config or _config()))


def test_upload_create_poll_parse_delete(google):
    done = _interaction("Hi there", [_word("Hi", 0.1, 0.4), _word("there", 0.5, 1.0)])
    fake = google(FakeGoogle(polls=[_interaction(status="in_progress"), done]))
    t = _run()
    assert t.text == "Hi there" and len(t.words) == 2
    assert [c for c in fake.calls if c[0] != "GET"] == [
        ("POST", "/upload/v1beta/files"), ("POST", "/session/1"),
        ("POST", "/v1beta/interactions"), ("DELETE", "/v1beta/files/abc"),
    ]
    assert fake.calls.count(("GET", "/v1beta/interactions/i1")) == 2
    assert fake.bodies["POST /session/1"] == b"RIFF...."
    start = fake.headers["POST /upload/v1beta/files"]
    assert start["x-goog-api-key"] == "sekrit"
    assert start["x-goog-upload-command"] == "start"
    assert start["x-goog-upload-header-content-type"] == "audio/wav"
    assert start["x-goog-upload-header-content-length"] == "8"
    assert fake.headers["POST /session/1"]["x-goog-upload-command"] == "upload, finalize"
    create = json.loads(fake.bodies["POST /v1beta/interactions"])
    assert create["input"][0]["uri"] == FILE["uri"]
    assert fake.headers["POST /v1beta/interactions"]["x-goog-api-key"] == "sekrit"


def test_an_interaction_that_completes_immediately_is_not_polled(google):
    fake = google(FakeGoogle(create=_interaction("Quick.")))
    assert _run().text == "Quick."
    assert ("GET", "/v1beta/interactions/i1") not in fake.calls


def test_a_processing_file_is_awaited_before_the_interaction_is_created(google):
    fake = google(FakeGoogle(file={**FILE, "state": "PROCESSING"}, create=_interaction("Ok.")))
    _run()
    assert fake.calls.index(("GET", "/v1beta/files/abc")) < fake.calls.index(
        ("POST", "/v1beta/interactions"))


def test_a_failed_interaction_is_an_error_and_the_file_is_still_deleted(google):
    failed = _interaction(status="failed", errors=[{"code": 500, "message": "model fell over"}])
    fake = google(FakeGoogle(polls=[failed]))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.recoverable is True and "model fell over" in str(exc.value)
    assert ("DELETE", "/v1beta/files/abc") in fake.calls


def test_an_invalid_request_failure_is_not_recoverable(google):
    failed = _interaction(status="failed", errors=[{"code": 400, "message": "too long to diarize"}])
    google(FakeGoogle(polls=[failed]))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.recoverable is False


@pytest.mark.parametrize(("status", "recoverable"), [
    ("cancelled", True), ("incomplete", False), ("requires_action", False),
    ("requires_continuation", False),
])
def test_other_terminal_statuses(google, status, recoverable):
    google(FakeGoogle(polls=[_interaction(status=status)]))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.recoverable is recoverable


def test_a_stuck_interaction_times_out_and_is_cancelled(google, monkeypatch):
    monkeypatch.setattr(batch, "POLL_TIMEOUT", -1.0)
    fake = google(FakeGoogle())
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.code == "timeout" and exc.value.recoverable is True
    assert ("POST", "/v1beta/interactions/i1/cancel") in fake.calls


@pytest.mark.parametrize(("status", "recoverable"), [
    (400, False), (401, False), (403, False), (404, False), (413, False),
    (429, True), (500, True), (503, True),
])
def test_http_status_classification(google, status, recoverable):
    fake = google(FakeGoogle(fail={
        "POST /v1beta/interactions": httpx.Response(status, json={"error": {"message": "nope"}})}))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.code == str(status) and exc.value.recoverable is recoverable
    assert ("DELETE", "/v1beta/files/abc") in fake.calls


def test_upload_errors_are_classified_too(google):
    google(FakeGoogle(fail={"POST /upload/v1beta/files": httpx.Response(429, text="slow down")}))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert exc.value.recoverable is True


def test_the_api_key_is_stripped_from_error_text(google):
    google(FakeGoogle(fail={
        "POST /v1beta/interactions": httpx.Response(400, text="bad key=sekrit")}))
    with pytest.raises(ProviderStreamError) as exc:
        _run()
    assert "sekrit" not in str(exc.value) and "***" in str(exc.value)


def test_timeouts_and_transport_errors_are_recoverable(google):
    for error, code in ((httpx.ReadTimeout("slow"), "timeout"),
                        (httpx.ConnectError("sekrit"), "")):
        google(FakeGoogle(raises=error))
        with pytest.raises(ProviderStreamError) as exc:
            _run()
        assert exc.value.recoverable is True and exc.value.code == code
        assert "sekrit" not in str(exc.value)


def test_delete_failure_does_not_mask_the_transcript(google):
    google(FakeGoogle(
        create=_interaction("Done."),
        fail={"DELETE /v1beta/files/abc": httpx.Response(500, text="oops")},
    ))
    assert _run().text == "Done."


# ---------------------------------------------------------------------- wiring


def test_registered_for_batch_with_the_documented_capabilities():
    from speechrouter_gateway.providers.registry import stt_batch_provider

    registered = stt_batch_provider("gemini")
    assert registered is not None
    caps = registered.capabilities
    assert caps.batch and caps.word_timestamps and caps.diarization
    assert caps.keyterms and caps.keyterms_max == 1000


def test_batch_slug_resolves_and_prices_from_the_catalog():
    from speechrouter_gateway.config import Settings
    from speechrouter_gateway.router.catalog import Catalog
    from speechrouter_gateway.router.resolver import ResolveError, StreamRequest, resolve_batch

    catalog = Catalog.load()
    resolved = resolve_batch(
        "gemini/gemini-transcribe-1", StreamRequest(diarization=True),
        Settings(gemini_api_key="x", _env_file=None), catalog,
    )
    assert resolved.config.model == MODEL and resolved.config.diarization
    entry = catalog.find("gemini/gemini-transcribe-1")
    assert abs(entry["pricing"]["per_second_usd"] - 0.192 / 3600) < 1e-12
    with pytest.raises(ResolveError):  # the live slug is not a batch model
        resolve_batch("gemini/gemini-transcribe-live-1", StreamRequest(),
                      Settings(gemini_api_key="x", _env_file=None), catalog)
    with pytest.raises(ResolveError):  # no key, no model
        resolve_batch("gemini/gemini-transcribe-1", StreamRequest(),
                      Settings(gemini_api_key="", _env_file=None), catalog)
