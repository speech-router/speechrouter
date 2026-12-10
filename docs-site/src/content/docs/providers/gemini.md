---
title: Gemini
description: Gemini Transcribe Live 1 ($0.384/hr) and Transcribe 1 batch ($0.192/hr, word timings and speakers) — 83 languages, custom vocabulary, and a SMART mode that cleans up disfluencies.
sidebar: { order: 9 }
---

Gemini Transcribe Live 1 ($0.384/hr) and Transcribe 1 batch ($0.192/hr, word timings and speakers) — 83 languages, custom vocabulary, and a SMART mode that cleans up disfluencies.

All prices are the vendor's public list price — 0% markup. Extra provider
knobs pass through untouched via `provider_params`.

| Model | Modes | List price | Diarization | Word timings |
| --- | --- | --- | --- | --- |
| `gemini/gemini-3.5-transcribe-live` | streaming | $0.3/hr | <span class="sr-no">—</span> | <span class="sr-no">—</span> |
| `gemini/gemini-transcribe-live-1` | streaming | $0.384/hr | <span class="sr-no">—</span> | <span class="sr-no">—</span> |
| `gemini/gemini-transcribe-1` | batch | $0.192/hr | <span class="sr-yes">✓</span> | <span class="sr-yes">✓</span> |

## Text-to-speech

Token prices are per 1M tokens; "+" means any account or library voice id is accepted. [Text-to-speech guide](/guides/tts/).

| Model | List price | Formats | Voices |
| --- | --- | --- | --- |
| `gemini/gemini-3.8-flash-tts` | $0.5 text in · $9 audio out (from 2027-01-01: $1 text in · $18 audio out) | pcm, wav, mulaw, alaw | 30 |
| `gemini/gemini-3.8-flash-lite-tts` | $0.5 text in · $6 audio out (from 2027-01-01: $1 text in · $12 audio out) | pcm, wav, mulaw, alaw | 30 |

## Live voice

Speech-to-speech sessions in the vendor's own protocol (`gemini-live`). Prices
per 1M tokens. [Live voice guide](/guides/live/).

| Model | List price |
| --- | --- |
| `gemini/gemini-3.8-live` | $0.75 text in · $3 audio in · $1 image in · $4.5 text out · $12 audio out |
| `gemini/gemini-3.8-live-extended-thinking` | $0.75 text in · $3 audio in · $1 image in · $4.5 text out · $12 audio out |
| `gemini/gemini-2.5-flash-native-audio-preview-12-2025` (deprecated) | $0.5 text in · $3 audio in · $3 image in · $2 text out · $12 audio out |

## Provider options

Reach past the unified surface with [`provider_params`](/guides/streaming/#query-parameters)
— forwarded streaming → the Live API `setup` message; batch → the Interactions API request body. Typed in the SDKs as
`{provider}Params` interfaces (`providerParams` option / `provider_params=` kwarg).

:::note
Keys are the Live API's own camelCase field names, and batch accepts the same ones. `mode`, `languageCodes`, `customVocabulary` and `sourceText` are merged into setup.inputAudioTranscription (streaming) or generation_config.transcription_config (batch, where the adapter renames them); anything else lands at the top level of `setup` or of the interaction request body (batch deep-merges objects, so `generation_config.max_output_tokens` works). `model` and `sessionResumption` are owned by the adapter on streaming — it reconnects on its own around the ~10-minute connection cap — and `model`, `input`, `background` and `store` on batch; owned keys are dropped with a warning. The unified `language` sets languageCodes and `keyterms` sets customVocabulary; restating them here overrides that. Batch defaults to VERBATIM with word timestamps, adds speaker labels when `diarization` is set, and refuses SMART together with diarization. `gemini-transcribe-live-1` takes 8 kHz or 16 kHz PCM; `gemini-3.5-transcribe-live` takes 16 kHz only.
:::

| Param | Type | Default | Applies to | What it does |
| --- | --- | --- | --- | --- |
| `mode` | `VERBATIM` · `SMART` | `"VERBATIM"` | streaming · batch | VERBATIM keeps fillers, repetitions and false starts; SMART removes disfluencies and applies punctuation, grammar and casing. SMART returns no word timings or speakers |
| `languageCodes` | array | — | streaming · batch | BCP-47 codes to constrain recognition; empty (the default) means automatic detection. Use this instead of `language` to allow several languages |
| `customVocabulary` | array | — | streaming · batch | Up to 1000 phrases biasing recognition toward domain terms; Google recommends staying near 100. Same field the unified `keyterms` sets |
| `sourceText` | string | — | streaming · batch | SMART mode only: up to 64 KiB of reference text (names, terminology, prior notes) the model may draw spellings from |
| `realtimeInputConfig` | object | — | streaming | Voice-activity tuning, e.g. {"automaticActivityDetection": {"silenceDurationMs": 500, "prefixPaddingMs": 100}}; set automaticActivityDetection.disabled to drive turns yourself |

## Try it

```bash
curl -s https://api.speechrouter.ai/v1/audio/transcriptions \
  -H "Authorization: Bearer $SPEECHROUTER_API_KEY" \
  -F model=gemini/gemini-transcribe-1 \
  -F file=@audio.wav
```

<sub>Generated from the gateway catalog — the billing engine's own source of truth.</sub>
