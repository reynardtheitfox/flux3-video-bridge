# Nous Managed Video Bridge

A narrow LAN sidecar that translates Marinara Engine's local ComfyUI video protocol (plus a deliberately small OpenRouter-like `/v1/videos` API) into Hermes Agent's Nous-managed FAL video queue.

Release `0.2.4` is pinned to **PixVerse v6**. It does not use the retired FLUX 3 promotional gateway and cannot select premium FAL video families.

## Why PixVerse v6

PixVerse v6 is Hermes' default cheap-tier FAL family and supports both text-to-video and image-to-video, 1–15 second clips, 360p–1080p output, negative prompts at the provider level, and generated audio. The bridge deliberately narrows that surface to 5–15 seconds, 720p, and Marinara's 16:9/9:16 workflow contract.

For recurring furry or other stylized characters, use **image-to-video** with a clean canonical character image. Text-to-video is useful for one-offs and connection testing but is not an identity system.

## Request flow

```text
Marinara Engine
  -> secret-prefixed LAN ComfyUI compatibility API
  -> validated persistent local job
  -> Hermes' PixVerse payload contract
  -> Nous-managed fal-queue
  -> bounded SSRF-safe MP4 download
  -> Marinara history/view response
```

The bridge calls the deterministic video provider directly. It does not invoke an LLM, expose a general Hermes tool runner, or permit arbitrary ComfyUI workflows.

## Security model

- LAN-only service; do not publish port `8650`, place it behind Nginx Proxy Manager, or forward it through the router.
- Secret-prefixed ComfyUI routes and bearer-authenticated `/v1/videos` routes.
- Exactly one allowlisted workflow node: `HermesVideoGenerate` (legacy `HermesFlux3Video` remains accepted only for migration).
- Exactly one billable model: `pixverse-v6`.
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

> **Billing warning:** Marinara's **Test Video** button submits a real provider request. Deployment and health checks do not press it automatically.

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

Tests use fake managed queue handles plus synthetic MP4 and image payloads. They do not submit paid video jobs.

## Deployment

The image is published as:

```text
ghcr.io/reynardtheitfox/flux3-video-bridge:0.2.4
```

Production is controlled by Mini. Do not give the static-build host production write credentials. Verify the immutable image digest and GitHub release workflow before changing the running Compose image.

Health check:

```bash
curl --fail --silent http://192.168.8.82:8650/healthz
```

Expected shape:

```json
{"status":"ok","active_jobs":0,"worker_running":true}
```

A healthy response verifies the local service only; it does not submit a provider request or prove a paid generation completed.
