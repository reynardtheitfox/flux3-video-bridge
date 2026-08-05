# Hermes Managed Media Bridge

A narrow LAN sidecar that translates Marinara Engine's ComfyUI media protocol into Hermes-managed image and video generation. Video uses Nous-managed FAL/PixVerse v6; image jobs call a bearer-authenticated Hermes gateway plugin that invokes the profile's configured `image_generate` backend directly.

Release `0.3.0` retains the Calls first-frame fix from `0.2.4` and adds durable text-to-image jobs. Video remains pinned to **PixVerse v6**. Image model selection remains owned by Hermes; Sai's active provider is `openai-codex`, whose default is `gpt-image-2-medium`.

## Why PixVerse v6

PixVerse v6 is Hermes' default cheap-tier FAL family and supports both text-to-video and image-to-video, 1–15 second clips, 360p–1080p output, negative prompts at the provider level, and generated audio. The bridge deliberately narrows that surface to 5–15 seconds, 720p, and Marinara's 16:9/9:16 workflow contract.

For recurring furry or other stylized characters, use **image-to-video** with a clean canonical character image. Text-to-video is useful for one-offs and connection testing but is not an identity system.

## Request flow

```text
Marinara Engine
  -> secret-prefixed LAN ComfyUI compatibility API
  -> validated persistent local job
  -> video: Hermes PixVerse contract -> Nous-managed FAL -> bounded MP4
  -> image: authenticated Hermes plugin -> configured image_generate backend -> bounded image
  -> Marinara history/view response
```

Neither path invokes an LLM agent. The image plugin calls the registered `image_generate` handler directly and exposes no general tool runner. The bridge permits only its allowlisted media nodes, not arbitrary ComfyUI workflows.

## Security model

- LAN-only service; do not publish port `8650`, place it behind Nginx Proxy Manager, or forward it through the router.
- Secret-prefixed ComfyUI routes and bearer-authenticated `/v1/videos` routes.
- Exactly one allowlisted node per workflow: `HermesVideoGenerate` (legacy `HermesFlux3Video` remains accepted only for migration) or `HermesImageGenerate`.
- Exactly one billable model: `pixverse-v6`.
- Image prompts are capped at 20,000 characters; image results are limited to PNG/JPEG/WebP and 25 MiB.
- The media bridge receives only a dedicated image-tool bearer token. It never mounts, reads, copies, refreshes, or writes Codex OAuth state.
- The image endpoint runs inside Hermes' gateway process, so the canonical provider registry and OAuth lock/refresh authority remain with Hermes.
- Uploaded PNG/JPEG/WebP files are fully decoded and verified before queueing, with an 8,192-pixel edge limit and a 16-megapixel area limit.
- Authenticated `/v1/videos` validation is single-flight: overload receives HTTP 429 before a second large body is parsed, and queue-full requests are rejected before body processing.
- Opening-frame bytes are converted to a Base64 data URI only in worker memory. The URI is not stored in SQLite or logged.
- Result downloads require HTTPS, use Hermes' redirect-aware SSRF guard, stream to an exclusive temporary file, enforce a hard byte limit, verify MP4 structure, and rename atomically.
- Hermes' authoritative shared Nous OAuth parent directory is mounted read-only from `.../shared/`. Mounting the parent—not the JSON file alone—ensures Hermes' atomic token replacements remain visible. The bridge permits only `nous_auth.{json,lock}` plus the inert legacy `nous-oauth/` directory, acquires Hermes' shared lock, rejects expired/expiring tokens, and reads the current access token per managed operation; it never refreshes or writes OAuth state.
- Upstream errors are sanitized. Provider URLs, signed media URLs, raw response bodies, tokens, and request payloads are not logged.
- A local job ID is supplied as the provider idempotency key.
- Restart during an ambiguous paid submission fails the job closed and never resubmits it automatically.
- The container runs as UID:GID `1000:10000`, drops capabilities after initialization, and uses a read-only root filesystem in production.

## Marinara Engine configuration

For Marinara's built-in video features, use **Video Generation -> ComfyUI**.

- **Base URL:** the full private bridge URL, including the secret prefix
- **API key:** blank for the prefixed ComfyUI connection
- **Model:** manually enter `pixverse-v6`
- **Fetch Models:** do not use it with Marinara v2.4.0; that version rejects LAN video-discovery URLs before sending the request
- **Workflow:** paste `marinara-workflow.json` as API-format JSON

```json
{
  "1": {
    "class_type": "HermesVideoGenerate",
    "inputs": {
      "prompt": "%prompt%",
      "duration_seconds": "%duration_seconds%",
      "aspect_ratio": "16:9",
      "resolution": "720p",
      "generate_audio": true,
      "image": "%reference_image_name%"
    }
  }
}
```

Marinara's unresolved literal `%reference_image_name%` is treated as no image for its text-only test request. Any other image name must match a validated upload belonging to that request lifecycle.

### Calls 1.0.9 connection

Calls 1.0.9 bundles an older video dispatcher that does not support Marinara's `comfyui` service identifier. Create a separate **Video Generation -> OpenRouter Video** connection for Calls:

- **Base URL:** `http://192.168.8.82:8650/v1`
- **API key:** the private `BRIDGE_API_KEY` value; never publish or screenshot it
- **Model:** `pixverse-v6`
- **Duration:** 5 seconds
- **Aspect ratio:** 16:9
- **Resolution:** 720p

Select this connection in **Generate Clips**. The authenticated `/v1/videos` route accepts Calls' inline PNG/JPEG/WebP `first_frame` and uses it for PixVerse image-to-video. Calls currently duplicates the avatar as `last_frame` to request a loop; the bridge accepts that only when it is byte-for-byte identical to `first_frame`. Distinct last frames and remote frame URLs fail closed.

### Image generation through Hermes/Codex

Create a separate **Image Generation -> ComfyUI** connection:

- **Base URL:** the full private bridge URL including its secret prefix, such as `http://192.168.8.82:8650/[REDACTED]`
- **API key:** blank
- **Model:** `gpt-image-2-medium` (connection label only; Hermes remains authoritative)
- **Workflow:** paste `marinara-image-workflow.json`

```json
{
  "image": {
    "class_type": "HermesImageGenerate",
    "inputs": {
      "prompt": "%prompt%",
      "width": "%width%",
      "height": "%height%"
    }
  }
}
```

Marinara replaces those placeholders before queueing, leaving width and height as quoted decimal-integer strings. The bridge accepts that exact form, enforces the 64–8,192 bounds, and converts dimensions into Hermes' `landscape`, `square`, or `portrait` aspect ratios. This initial lane is text-to-image only; reference-image/edit requests are intentionally not accepted by the custom node.

> **Usage warning:** Marinara's **Test Video** and image-generation buttons submit real provider requests. Deployment and health checks never press them automatically.

## Character workflow

For better furry/anthropomorphic identity continuity:

1. Start with one high-resolution image of the exact character in the intended rendering style and shot framing.
2. Keep species, markings, muzzle shape, eye color, hairstyle, clothing, and accessories visible and unambiguous.
3. Ask primarily for motion: body action, facial motion, secondary fur/clothing motion, camera movement, and lighting changes.
4. Keep the first clip to 5 seconds and use restrained movement while validating identity.
5. Reuse the same canonical image or a deliberately generated next keyframe across related shots.

Example image-to-video motion prompt:

```text
The anthropomorphic arctic fox looks toward camera, gives a small confident smile, and gently flicks his black-tipped tail. His messy black hair and gray hoodie move subtly in a soft breeze. Preserve the exact white-and-black fur markings, yellow eyes, rectangular black glasses, body proportions, clothing, and clean stylized 3D character design from the opening frame. Slow cinematic push-in, stable anatomy, natural restrained motion, warm evening rim light.
```

## Required environment

```dotenv
BRIDGE_URL_PREFIX=/use-a-long-random-prefix
BRIDGE_API_KEY=use-a-separate-long-random-bearer-token
BRIDGE_DATA_DIR=/config/bridge
BRIDGE_MAX_IMAGE_BYTES=26214400
IMAGE_TOOL_URL=http://192.168.8.218:8646
IMAGE_TOOL_API_KEY=use-a-third-long-random-bearer-token
IMAGE_TOOL_TIMEOUT_SECONDS=600
HERMES_HOME=/config/hermes
HERMES_SHARED_AUTH_DIR=/nous-shared
```

Keep `.env` and deployment Compose files mode `0600`. Do not record real secret values in documentation, source control, screenshots, or support logs.

## Development

```bash
uv sync --dev --frozen
uv run pytest
uv run ruff check app tests
```

Tests use fake managed queue handles plus synthetic MP4 and image payloads. They do not submit image or video generation jobs.

## Deployment

The image is published as:

```text
ghcr.io/reynardtheitfox/flux3-video-bridge:0.3.0
```

Production is controlled by Mini. Do not give the static-build host production write credentials. Verify the immutable image digest and GitHub release workflow before changing the running Compose image.

Health check:

```bash
curl --fail --silent http://192.168.8.82:8650/healthz
```

Expected shape:

```json
{"status":"ok","active_jobs":0,"worker_running":true,"image_generation_configured":true}
```

A healthy response verifies the local service only; it does not submit a provider request or prove a paid generation completed.
