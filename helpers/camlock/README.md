# Callboard Camlock helper

Build the helper from the Callboard checkout or source archive using `uv build helpers/camlock`.
Install its wheel alongside the Camlock wheel built from the local revision that includes both
Decisions and strict JSON decoding. Both scoring modes require a callable `Client.decide` and
`camlock.REJECTS_DUPLICATE_JSON_KEYS = True`. The helper checks both before setup and scoring.
Published Camlock 0.2.0 and the earlier Decisions development wheel lack the required capabilities.
Use a dedicated Python 3.13 environment, including when Callboard itself came from Homebrew.
The tested Camlock revision is `add5c79`. From that checkout, `uv build --wheel python`
builds the dependency wheel. Raise the helper's minimum Camlock dependency when the combined
revision is released.

```sh
uv venv --python 3.13 "$HOME/.local/share/callboard-camlock"
uv pip install --python "$HOME/.local/share/callboard-camlock/bin/python" CAMLOCK_WHEEL HELPER_WHEEL
callboard security setup --mode llm --model MODEL_ID --consent \
  --helper "$HOME/.local/share/callboard-camlock/bin/callboard-camlock"
```

Replace `CAMLOCK_WHEEL` and `HELPER_WHEEL` with the wheel paths and `MODEL_ID` with the exact model
ID. Use a concrete model or serving revision. The helper rejects known routers, presets and
tool-enabling variants such as `:online`. The setup command delegates credential selection to
Camlock. Enabling screening sends message subjects, bodies and attachment basenames to the chosen
provider. [OpenRouter routing](https://openrouter.ai/docs/guides/routing/routers/overview)
[Model variants](https://openrouter.ai/docs/guides/routing/model-variants/overview)
[Presets](https://openrouter.ai/docs/guides/features/presets)

## Helper protocol

Callboard invokes `callboard-camlock setup MODE CREDENTIAL_REF` with the user's terminal input.
The helper checks mode support before prompting for credentials. Prompts go to stderr. Successful
setup prints one UTF-8 JSON object with `version` set to `1`, the selected `mode`, `provider` set
to `"openrouter"`, and `credential_source` set to `"environment"` or `"app_key"`. Callboard
stores the verified helper's absolute path and publishes a fresh reference when setup selects
an application key. The reference is 32 lowercase hexadecimal characters.

`callboard-camlock score` reads one UTF-8 JSON object with these fields.

| Field | Value |
| --- | --- |
| `version` | `1` |
| `mode` | `"llm"` or `"decisions"` |
| `model` | The exact selected model ID |
| `provider` | `"openrouter"` |
| `credential_source` | `"environment"` or `"app_key"` |
| `credential_ref` | The configured application key reference, present for `"app_key"` |
| `timeout` | Model deadline in seconds |
| `content` | An object with nullable string `subject`, string `body`, and an array of string `filenames` |

The request is at most 65,536 bytes and 32 filenames. Success prints one UTF-8 JSON object of at
most 8,192 bytes, with the fields `version`, `model` (the actual model ID), `scores` and `usage`.
The three required scores are `authority_impersonation`, `private_data_request` and
`instruction_subversion`. Each ranges from 0 to 1. Usage is `null` when unavailable. Otherwise it
contains nullable `prompt_tokens`, `completion_tokens`, `reasoning_tokens` and `cost` in US dollars.

| Exit | Callboard `screening_failure` |
| --- | --- |
| 65 | `invalid_response` |
| 69 | `unsupported_mode` |
| 75 | `provider_error` |
| 76 | `rate_limited` |
| 77 | `credential_error` |
| 78 | `configuration_error` |
| 124 | `timeout` |

Use these exit statuses to report failures with fixed diagnostics. During scoring, Callboard
discards helper stderr and ignores the stdout body from a failed invocation. Unrecognized
nonzero statuses yield `helper_unavailable`. A cancelled setup exits 130.

Callboard applies the thresholds to the highest score and refuses the send when screening fails.
