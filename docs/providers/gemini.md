# Gemini Transcription — STT protocol brief

`gemini-3.5-transcribe-live` was live-verified 2026-08-26 and everything below that is not
marked otherwise describes it. `gemini-transcribe-live-1` and `gemini-transcribe-1` (added
2026-12-10) are **doc-sourced and NOT live-verified**: no API key was available. Their
sections are further down, and each claim there is tagged *(doc)*.

Docs: `ai.google.dev/gemini-api/docs/live-api/live-transcribe`, `ai.google.dev/api/live`,
`ai.google.dev/gemini-api/docs/live-session`, `ai.google.dev/gemini-api/docs/pricing`.

**Not Google Cloud Speech-to-Text.** The `google/*` models in this repo are Cloud STT v2:
gRPC, a GCP project, a service-account JSON, a 5-minute stream cap. This is the **Gemini
API** — WebSocket, a single `GEMINI_API_KEY` from AI Studio, its own quota and its own
billing line. Same vendor, different product, so it gets its own provider id and its own
credential rather than a fourth model under `google/`.

## Realtime WS

- Endpoint:
  `wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
- Auth: `?key=<API_KEY>` query param. (Ephemeral tokens exist for browser clients — a
  server-side gateway has no use for them.)
- Model: `gemini-3.5-transcribe-live`. The non-live `gemini-3.5-transcribe` is not in the
  catalog; its replacement `gemini-transcribe-1` is (see "Transcribe 1 batch").
- Handshake: first client frame is `setup`, server replies `setupComplete`. **Audio sent
  before `setupComplete` is dropped**, so `connect()` blocks on it — the
  `STTStreamProvider` contract already requires that.
- Audio up: JSON text frames, base64 inside
  `realtimeInput.audio {data, mimeType: "audio/pcm;rate=16000"}`. Raw 16-bit
  little-endian **mono PCM at 16 kHz**; docs recommend ~100 ms chunks.
- End of audio: `realtimeInput.audioStreamEnd: true`. **This is mandatory, not
  optional** *(live)*: stop sending audio and simply wait, and no final ever arrives —
  the endpointer does not fire on silence. A controlled A/B confirmed it (half the clip
  then `audioStreamEnd` → final in ~0.7 s; half the clip then 6 s of waiting → nothing).
  That makes the flush in `finish()` and the pre-swap flush in rotation load-bearing.
  The value must be the boolean `true`; the object form `{}` is rejected with a **1007**
  close, `Invalid value at 'realtime_input' (audio_stream_end)`.
- Manual VAD: `realtimeInputConfig.automaticActivityDetection.disabled` plus
  `activityStart` / `activityEnd` frames. Exposed through `provider_params`, not wired to
  a unified knob — nothing above the adapter has a push-to-talk concept.

```json
{"setup": {
  "model": "models/gemini-3.5-transcribe-live",
  "generationConfig": {"responseModalities": ["TEXT"]},
  "inputAudioTranscription": {"languageCodes": [], "customVocabulary": [], "mode": "VERBATIM"},
  "sessionResumption": {}
}}
```

## Response

JSON text frames. Two transcript fields, both under `serverContent`:

- `interimInputTranscription.text` — speculative partials while the speaker is talking.
- `inputTranscription.text` — finalized text, emitted at turn completion.

**The end-of-turn signal is `serverContent.generationComplete`, not `turnComplete`.**
*(live)* The docs describe `turnComplete`; this model never sends it. A 12.5 s utterance
produced 26 interim frames, then exactly one `inputTranscription`, then
`generationComplete`. The adapter accepts either key so a future `turnComplete` still
ends a stream cleanly — watching only for the documented one made `finish()` wait out its
full grace timeout on every single stream.

**`inputTranscription` is the whole utterance, not a fragment** *(live)*: one 196-char
final for the whole 12.5 s clip. Concatenating finals is still the right client
behaviour, but nothing needs reassembly.

Other frames seen on the wire: `setupComplete`, and bare `{"serverContent": {}}` with no
keys at all — harmless, and the parser must not trip on them. `usageMetadata` is
documented but **never arrives on this model** *(live)*; `sessionResumptionUpdate` never
arrives either (see below).

**No timestamps anywhere.** Docs are explicit: no word-level timestamps in live mode
(utterance-level only), no diarization, no confidence, no speaker labels — and no
timestamp field appears on the transcription payload at all. So every `Transcript` this
adapter emits has `start=None`, `end=None`, `words=None`, exactly like `telnyx`.

That has one consequence worth stating plainly: `router/session.py` `_normalize()`
suppresses replayed finals by comparing a final's `end` against `_last_final_end`, and a
final with no `end` never reaches that gate. **Failover into or out of this provider can
therefore repeat text covering ring-buffer audio.** Synthesising an `end` from the ingest
cursor would make the gate look like it works while deduping on a number the provider
never reported, so the adapter does not do it. Fixing this properly means a
sequence-based dedup path in the session layer, not a fake timestamp in the adapter.

## Connection lifetime and rotation

- Audio-only Live sessions run to 15 minutes, but **the connection itself lives about 10
  minutes**; the server sends `goAway {timeLeft}` and then closes as ABORTED. The
  live-transcribe page states the shorter figure directly: "sessions support continuous
  streaming for up to 10 minutes".
- `sessionResumption` is accepted in `setup`, but **this model issues no handles**
  *(live)* — zero `sessionResumptionUpdate` frames across a full stream. So rotation
  reconnects as a fresh session. That costs nothing for transcription (there is no
  conversational context to carry), and the request stays in the setup message for
  whenever it starts working.
- The adapter therefore **rotates its own socket** at 9:00, or immediately on `goAway`.
  Same shape as `google/adapter.py`, which rotates under Cloud STT's 5-minute cap. Before
  the swap it sends `audioStreamEnd` on the outgoing socket and reads for up to 1.5 s so
  the in-flight utterance arrives as a final instead of being lost. Audio arriving during
  the swap is buffered (capped at 30 s) rather than blocking `send_audio`: a stall there
  would surface as a latency spike in a live agent every nine minutes.
- **Verified end to end** *(live)*: with `ROTATE_SECONDS` shrunk to 12 s, ~40 s of audio
  crossed three rotation boundaries and produced three finals with no gap — the tail of
  each pass reappears at the head of the next final, which is the buffered audio arriving
  on the new socket exactly as designed.
- `contextWindowCompression` is the vendor's own answer to the length limit, but it
  extends the *session*, not the *connection* — it does not remove the need to rotate.
  Reachable through `provider_params` for callers who want it.

## Options

- `languageCodes: []` is the API's spelling of automatic detection; a list constrains
  recognition. ~85 BCP-47 codes, in `models.json`.
- `customVocabulary`: up to 1000 phrases, "best results with ≤100". Mapped from the
  unified `keyterms` → `Capabilities.keyterms_max = 1000`.
- `mode`: `VERBATIM` (default — keeps fillers, repetitions, false starts) or `SMART`
  (disfluency removal, punctuation, grammar, casing). Docs note SMART cannot combine with
  word annotations, which costs us nothing since there are no word timings either way.

## Errors

- Bad key shows up either as a failed upgrade (401/403) or as a close after `setup`;
  both paths are handled, and the key is stripped from error text before it can reach a
  log (`websockets`' `InvalidURI` quotes the URL back).
- Application errors arrive as `{"error": {"code", "message", "status"}}`.
  `INVALID_ARGUMENT` / `PERMISSION_DENIED` / `NOT_FOUND` / `UNAUTHENTICATED` are
  unrecoverable — the same setup reproduces them exactly. Everything else, plus close
  codes other than 1008, is recoverable and triggers failover.

## Pricing — CHECK THIS BEFORE IT BILLS ANYONE

`models.json` carries **`per_audio_hour_usd: 0.30`**, the announced headline rate.

**It does not match the published pricing page**, and that page is the only Google
source found for this model's rates (`ai.google.dev/gemini-api/docs/pricing`, read
2026-08-26; the launch post, `blog.google/.../gemini-3-5-transcribe/`, quotes no price
at all). The page bills tokens, not minutes:

| Line | Rate |
| --- | --- |
| Input (audio) | `$3.50/1M` or **`$0.005/min`** |
| Output (text) | `$21.00/1M` or **`$0.004/min`** |
| Google's own blended footnote | **`~$0.009/min`** = **$0.54/hr**, at 25 audio tok/sec in and 175 text tok/min out |

$0.30/hr is exactly $0.005/min — **the audio-input line on its own**, with the text
output unpriced. So either the announced headline supersedes the page (and the page is
stale), or $0.30/hr undercounts by whatever the text output costs, which on Google's own
25/175 token assumption is ~$0.24/hr more.

We meter and bill from this number. Close it with the `usage` experiment in
`scripts/gemini_probe.py`: it reads `usageMetadata` off a real stream and prints actual
$/min next to the catalog rate. Until then, treat $0.30/hr as **unverified**.

For reference the non-live `gemini-3.5-transcribe` blends to ~$0.005/min on the same page.

## Verified against a live key (2026-08-26)

Run: `scripts/gemini_probe.py --exp all`, plus a shortened-timer integration run of the
real adapter. Everything below is measured, not read.

| Question | Answer |
| --- | --- |
| Whole utterances or fragments? | **Whole.** One 196-char final for a 12.5 s clip, after 26 interims. |
| Does `sessionResumption` issue handles? | **No.** Zero handles; rotation reconnects fresh. |
| Does `audioStreamEnd` flush the tail? | **Yes, and it is the only way** — without it nothing arrives at all. |
| Is the connection reusable after it? | Not needed either way: rotation and `finish()` both discard that socket. |
| End-of-turn signal | **`generationComplete`** — `turnComplete` is documented but never sent. |
| Is a non-16k rate accepted? | The mimeType rate is **honoured, not ignored**: 16 k audio declared as 8 k transcribed as garbage rather than erroring. Real 8 k audio would likely work, but only 16000 is claimed in `models.json`. |
| Does `SMART` mode work? | **Yes.** `"Um, let's meet Tuesday—no, Wednesday—…, uh, cover everything"` → `"Let's meet Wednesday to review…cover everything"`. |
| Can token spend be metered? | **No.** `usageMetadata` never arrives — see Pricing. |

## Open

1. **Which price is right — $0.30/hr or $0.54/hr?** See Pricing. The wire cannot answer
   it: `usageMetadata` is never sent, so the `usage` probe experiment comes back empty.
   Next best source is the billing console after a day of real traffic.
2. Does the ~10-minute cap really land at 10 minutes? Rotation is verified, but at a
   shortened timer; the real `goAway` has not been observed. `ROTATE_SECONDS = 540` has
   90 s of headroom against the documented figure either way.
3. Should `generationComplete` map to `utterance_end`? It is a real VAD edge, but
   `UtteranceEnd.at` is a timestamp and this wire has none — so it is deliberately not
   emitted rather than emitted with a fabricated time.
4. ~~`gemini-3.5-transcribe` (non-live) as a batch model.~~ Resolved 2026-12-10 by
   `gemini/batch.py`, which serves its replacement `gemini-transcribe-1` over the
   Interactions API. The 3.5 batch model is deliberately not added. The adapter is
   doc-sourced; see "Transcribe 1 batch" below for what a live run must confirm.
5. Does 3.5 live stay available? Google's pricing page marks both 3.5 models
   "Previous-generation" and recommends the new ones, but lists no shutdown date, so the
   slug stays. Re-check before relying on it.
6. Live 1, all unverified: 8 kHz output quality, whether SMART finals really are cumulative
   (and whether interims are), what a rewrite looks like on the wire, and where
   `languageCode` sits. `scripts/gemini_probe.py` hardcodes the 3.5 `MODEL`; point
   it at `gemini-transcribe-live-1` in SMART mode with a spoken correction before
   trusting the rewrite policy.
7. Transcribe 1 batch: the six points under "A live run must settle".

## Live 1 (`gemini-transcribe-live-1`, added 2026-12-10) — documented, NOT live-verified

Sources: `aistudio.google.com/docs/live-api/live-transcribe`, `/docs/models/gemini-transcribe-1`,
`/docs/pricing`, read 2026-12-10. Same WebSocket endpoint and setup shape as 3.5; the
differences live in `LIVE_MODELS` (a model-id table, not branches):

| | `gemini-3.5-transcribe-live` | `gemini-transcribe-live-1` |
| --- | --- | --- |
| PCM rates | 16000 (measured) | 8000 and 16000 *(doc)*: `audio/pcm;rate=8000` |
| SMART final | whole utterance (measured) | cumulative session text, replaces the buffer *(doc)* |
| `languageCode` on a final | not seen | "when available" *(doc)* |

- **Sample rate.** `connect()` refuses a rate the model's table entry lacks, as a
  non-recoverable error. That is new for 3.5: it previously forwarded any rate, and 8 kHz
  audio declared as 8 kHz was never verified there (see the 3.5 table above). The doc
  recommends 100 ms chunks, 800 frames at 8 kHz.
- **SMART is cumulative on Live 1.** The doc says each final carries "the entire cumulative
  session transcript so far" and the client should replace its buffer; VERBATIM finals are
  segments to append. Our clients append, so `SmartCumulative` converts: when the new
  text extends the previous one, the final is the suffix. When a voice edit rewrote
  earlier text, that cannot be expressed as an append. **The choice made, unverified:**
  emit everything after the longest common word-aligned prefix, so the correction and any
  new text arrive, the unchanged head is not repeated, and the old wording stays in the
  client's buffer. A new text that is only a shorter prefix emits nothing. Each rewrite
  logs a warning with the character counts. If edits clear everything the doc says `text`
  is unset; it is read as an empty string, so the next turn emits in full. The tracker
  resets on every socket (rotation starts a new session). Interims are passed through
  as they arrive: the doc does not say whether they are cumulative in SMART mode.
- **3.5 is untouched.** The tracker only exists for Live 1 with `mode: SMART`.
- **`languageCode`.** The doc says the final arrives "along with the detected BCP-47
  `language_code` when available" and shows no payload. The adapter reads
  `inputTranscription.languageCode` (camelCase, like every other Live field) and prefers
  it to the requested language. If it is really elsewhere, `Transcript.lang` keeps the old
  behavior.
- **No timestamps or diarization.** `word_timestamp` or `diarization` inside
  `inputAudioTranscription` return `400 INVALID_ARGUMENT` in every mode *(doc)*. The adapter
  never sends them.
- `sourceText` (SMART only, up to 64 KiB) is now routed into `inputAudioTranscription`; before
  this it would have landed at the top level of `setup`. SMART voice edits have an
  effective 8,192-token per-turn output cap *(doc)*.
- Sessions stream for up to 10 minutes *(doc)*, matching the rotation at 9:00.
- Languages: the doc table lists 83 codes, identical to the 3.5 list. See Contradictions.

## Transcribe 1 batch (`gemini-transcribe-1`, added 2026-12-10) — documented, NOT live-verified

Sources: `aistudio.google.com/docs/transcribe`, `/docs/models/gemini-transcribe-1`,
`/api-reference/interactions-api`, `/api-reference/files`, `/docs/files`. Not Google Cloud
STT and not `generateContent`: it runs on the **Interactions API**. Auth is
`x-goog-api-key` on every call, the key never in a URL.

1. **Upload** *(doc: Files API curl example)*. `POST /upload/v1beta/files` with
   `X-Goog-Upload-Protocol: resumable`, `X-Goog-Upload-Command: start`,
   `X-Goog-Upload-Header-Content-Length`, `X-Goog-Upload-Header-Content-Type` and a
   `{"file": {"display_name": ...}}` body. The `x-goog-upload-url` response header takes
   the bytes with `X-Goog-Upload-Offset: 0` and `X-Goog-Upload-Command: upload, finalize`.
   The response's `file.uri` and `file.name` feed the next steps. Files expire after 48 h
   and the adapter deletes its own (`DELETE /v1beta/{file.name}`) in a `finally`,
   best effort. Inline base64 `data` exists in the Interaction schema and is not used: the
   transcribe page says to upload, and no inline size limit is documented.
2. **Create.** `POST /v1beta/interactions`:

   ```json
   {"model": "gemini-transcribe-1",
    "input": [{"type": "audio", "uri": "<file.uri>", "mime_type": "audio/wav"}],
    "generation_config": {"transcription_config": {
      "language_codes": [], "custom_vocabulary": ["..."],
      "mode": {"type": "verbatim", "timestamp_granularities": ["word"],
               "diarization_mode": "speaker"}}},
    "background": true}
   ```

   `mode` is the string `"smart"` (or `{"type": "smart", "source_text": ...}`) for SMART.
   SMART cannot combine with timestamps or diarization, so the adapter refuses SMART plus
   `diarization` before uploading anything. Default is verbatim with word timestamps;
   `diarization_mode: "speaker"` is added when the request asks for diarization.
   `language` becomes `language_codes` (`auto` or unset becomes `[]`) and `keyterms`
   becomes `custom_vocabulary` (capped at 1000).
3. **Poll.** `GET /v1beta/interactions/{id}`, 1 s backing off to 5 s, until `status` is
   `completed`. The enum is `in_progress`, `requires_action`, `completed`, `failed`,
   `cancelled`, `incomplete`, `requires_continuation`. `failed` and `cancelled` are
   recoverable unless the first `errors[]` entry carries a 4xx code; `incomplete`,
   `requires_action` and `requires_continuation` are not (the adapter has no continuation
   path). A 2 h poll ceiling covers the 8 h maximum recording. An interaction left
   unfinished is cancelled (`POST .../cancel`), best effort. `background: true` is sent on every
   request so long and short audio share one path; the docs show it only as an SDK
   argument, and the REST schema lists it as an input field.
4. **Parse.** Text is `steps[]` (type `model_output`) `.content[]` (type `text`) `.text`.
   Annotations are `{"type": "word_info", "text", "speaker": "spk:0", "language_code",
   "start_offset": "0.100s", "end_offset": "0.450s", "start_index", "end_index"}`;
   offsets are present with `timestamp_granularities` and `speaker` with
   `diarization_mode`. Offsets in seconds become `Word.start/end`, `spk:N` becomes
   `Word.speaker = N`, the first `language_code` becomes `Transcript.lang`.
   Annotations without offsets (SMART) produce no words.

Limits *(doc)*: recordings up to 8 h; diarization up to 15 min of audio and 8 speakers
(the adapter cannot see the duration, so a longer diarized request surfaces as the vendor's
4xx); 1000 custom-vocabulary terms; `source_text` up to 64 KiB. MIME types: wav, mp3, aiff,
aac, ogg, flac, mpeg, m4a, opus, webm, and `audio/l16;rate=<Hz>` (G.711 only inside a
container). Common aliases (`audio/x-wav`, `audio/mp4`, ...) are mapped; anything else is
refused before upload. Raw PCM sent as `audio/L16` gets `rate` from the request.

Errors: 429, 5xx, timeouts and transport failures are recoverable; any other non-200
(400, 401, 403, 404, 413) is not. The API key is stripped from every error string.
The Batch API (50% discount) is not supported for this model *(doc)*, so there is no
discounted slug.

**A live run must settle:** (a) the response really carries `steps` on `GET` without an
extra include parameter (the schema says steps appear "when included in the response";
a completed interaction with no `steps` key raises `no_steps`); (b) `background: true`
with the default `store` returns `in_progress` first and `GET` works; (c) the id format
(the doc example is `interactions/abc123xyz`; the adapter strips the prefix before
building paths); (d) `errors[].code` type and values on a failed interaction; (e) that
`file.state` is `ACTIVE` on return for audio; (f) the `languageCodes` plus word-offset
output on real audio.

## Pricing for the two new models

`models.json` carries Google's **blended** figures, as with the 3.5 headline rate, from
`aistudio.google.com/docs/pricing` (read 2026-12-10), assuming 25 audio tokens/s in and
175 text tokens/min out:

| Model | Input (audio) | Output (text) | Blended | Catalog `per_audio_hour_usd` |
| --- | --- | --- | --- | --- |
| `gemini-transcribe-live-1` | $2.50/1M, **$0.0038/min** | $15.00/1M, $0.0026/min | **$0.0064/min** | **0.384** |
| `gemini-transcribe-1` | $1.25/1M, **$0.0019/min** | $7.50/1M, $0.0013/min | **$0.0032/min** | **0.192** |

The input-only lines alone would be $0.228/hr and $0.114/hr. The blended figure is the
one chosen: transcription always produces output text, so billing input alone would
undercount, which is the open question on the 3.5 rate above. The blend depends on speech
rate; a very sparse or very dense recording bills differently. For reference, the same page
labels both 3.5 models "Previous-generation".

## Contradictions between the docs and the facts we started from

- **`output_text` is not a REST field.** The Interaction schema has `steps` and `errors`;
  `output_text` appears only in SDK samples. The adapter reads `steps[].content[].text`.
- **`errors` is plural** (`[{code, message}]`), not `error`.
- **The doc gives no REST for polling, Files upload or `background`.** The transcribe page
  shows SDK calls only. The Files upload protocol comes from `/docs/files`, the paths from
  the API reference, and `background` from the Interaction schema.
- **Language counts do not match their tables.** The live page says 88 languages and lists
  83 codes; the model page says "up to 93". Both tables are identical to the 3.5 list, so
  `models.json` carries those 83 (plus `auto`). Five to ten languages may be supported but
  unlisted; callers can still pass any code through `provider_params.languageCodes`.
- **Live 1 `languageCode` location** is not shown in any payload (see above).

## TTS (added 2026-10-13, SR-TTS-LIVE) — documented, NOT yet live-verified

- `POST v1beta/models/{m}:streamGenerateContent?alt=sse`, key in `x-goog-api-key` (never `?key=`).
- Body: `contents[{role:user, parts:[{text}]}]`, `generationConfig {responseModalities:["AUDIO"],
  speechConfig {voiceConfig {prebuiltVoiceConfig {voiceName}}, languageCode?}}`; multi-speaker via
  `provider_params.speechConfig.multiSpeakerVoiceConfig`.
- Output: `candidates[0].content.parts[].inlineData {mimeType:"audio/L16;codec=pcm;rate=24000", data}` —
  raw PCM only. The gateway wraps wav / G.711 (8 kHz).
- Style: no `instructions` field; the gateway prefixes the prompt (`"<instructions>: <text>"`), billed as
  text tokens.
- Usage: `usageMetadata {promptTokenCount (text in), candidatesTokenCount (audio out)}`, treated as
  cumulative (last wins). Fallback: 25 audio tokens/s, 4 chars/text token. **Probe:** `--exp gemini_tts`.
- Pricing: gemini-3.8-flash-tts $0.50 / $9.00 per 1M (text in / audio out), flash-lite $0.50 / $6.00,
  **doubling on 2027-01-01** (catalog `pricing_schedule`).

## Live passthrough (added 2026-10-13) — documented, NOT yet live-verified

- Same socket as transcription above; the gateway forwards frames verbatim. The model comes from
  `setup.model` in the FIRST frame, so the gateway reads one frame before dialing.
- google-genai (2.30) builds `wss://<base>/ws/google.ai.generativelanguage.<ver>.GenerativeService.
  BidiGenerateContent` and puts the key in its http_options headers (`x-goog-api-key`). Ephemeral
  `auth_tokens/…` switch to `BidiGenerateContentConstrained` with `Authorization: Token`. **It always
  forces `wss://`**, so a self-hosted gateway needs TLS for Gemini Live. The SDK sends snake_case
  top-level keys (`realtime_input`); the meter accepts both spellings.
- Server frames are JSON in **binary** WS frames; passthrough keeps the frame type.
- **Open: `usageMetadata` semantics on Live** — per message (sum) vs cumulative (max). Default
  `per_message` (`SPEECHROUTER_GEMINI_LIVE_USAGE_SEMANTICS`). Settle with `--exp gemini_live` plus the
  billing console. Modality split from `promptTokensDetails` / `responseTokensDetails`
  (`cacheTokensDetails` subtracted out); without details, prompt → audio in, response → audio out,
  flagged `units_estimated`.
- Fallback estimate: 1667 tok/min in, 1500 tok/min out (from the per-minute prices on Google's page).
- Pricing (per 1M): gemini-3.8-live text 0.75 / audio 3.00 / image·video 1.00 in, text 4.50 / audio 12.00 out.
