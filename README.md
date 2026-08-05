# Marinara Hermes Media Bridge

A narrow, authenticated bridge between [Marinara Engine](https://github.com/marinara-engine/marinara) and Hermes Agent's managed media-generation tools.

Release `0.3.2` keeps the proven image and Calls video paths and adds an authenticated OpenAI-compatible model catalog so Marinara can test the image connection without creating provider work.

> **Release status:** `Marinara Hermes Media Bridge` and `marinara-hermes-media-bridge` are the approved public identities. Publish and deploy only an immutable v0.3.2 image after every release gate passes.

## Capabilities

| Capability | Public API | Upstream authority | Status |
|---|---|---|---|
| Calls video | `POST /v1/videos` plus status/content routes | Request-selected Nous-managed FAL family | PixVerse production-proven; six model contracts tested |
| Marinara image generation | `POST /v1/images/generations` | Hermes `image_generate` provider | Deployed in v0.3.0; retained in v0.3.2 |
| Marinara connection validation | `GET /v1/models` | Static authenticated image catalog | No provider call and no queued job |
| Legacy Marinara workflows | Secret-prefixed ComfyUI compatibility routes | Same video/image workers | Migration compatibility |

The bridge does not run an LLM agent. It validates a narrow media request, persists a fail-closed local job, and invokes only the configured media operation.

## Architecture

```text
Marinara Engine
  |
  | HTTPS + BRIDGE_API_KEY
  v
https://bridge.s41.co/v1
  |
  v
Nginx Proxy Manager
  - valid TLS certificate
  - LAN access list
  - only /v1 and ACME paths proxied
  |
  v
Marinara Hermes Media Bridge (192.168.8.82:8650)
  |                                  |
  | video                            | image
  v                                  v
Hermes managed FAL client       HTTPS + dedicated bearer
  |                                  |
  v                                  v
PixVerse v6                    Hermes Image Tool API plugin
                                      |
                                      v
                              configured image_generate backend
```

The image plugin stays inside the Hermes gateway process. Provider selection, OAuth locking and refresh, model defaults, and credential persistence remain owned by Hermes. The bridge receives only a dedicated plugin bearer token and never receives Hermes' provider credentials or OAuth state.

## Authenticated `/v1` API

### Video

```text
POST /v1/videos
GET  /v1/videos/{job_id}
GET  /v1/videos/{job_id}/content
```

The video API accepts `ltx-2.3`, `pixverse-v6`, `veo3.1`, `seedance-2.0`, `kling-v3-4k`, and `happy-horse`. The request's `model` selects the real managed-FAL endpoint and model-specific payload mapping; omitted models default to `pixverse-v6` for backward compatibility. Calls' inline PNG/JPEG/WebP `first_frame` becomes the selected model's opening frame. A duplicated `last_frame` is accepted only when byte-identical to `first_frame`; distinct last frames and remote image URLs fail closed.

### Image

```text
GET  /v1/models
POST /v1/images/generations
```

Accepted OpenAI-compatible JSON subset:

```json
{
  "model": "gpt-image-2-medium",
  "prompt": "An anthropomorphic arctic fox beneath the stars",
  "n": 1,
  "size": "1536x1024",
  "output_format": "png"
}
```

The response uses OpenAI's `b64_json` shape:

```json
{
  "created": 1785900000,
  "data": [{"b64_json": "[BASE64_PNG]"}]
}
```

Constraints:

- text-to-image only;
- exactly one image per request;
- prompt maximum: 20,000 characters;
- dimensions: 64–8,192 per edge, mapped to Hermes `landscape`, `square`, or `portrait`;
- output is always validated and returned as PNG;
- generated image bytes are capped at 20 MiB so the base64 JSON response remains below Marinara's 30 MiB response limit;
- the request's `model` is a connection label only and cannot override Hermes' configured provider/model;
- image edits, client-supplied URLs, reference images, transparent output, and non-auto quality overrides are not exposed in `0.3.2`.

## Marinara connections

### Bridge Video — Calls

Create a **Video Generation** connection:

| Field | Value |
|---|---|
| Name | `Bridge Video` |
| Service | `OpenRouter Video` |
| Base URL | `https://bridge.s41.co/v1` |
| API key | the private `BRIDGE_API_KEY` value |
| Model | `pixverse-v6` |
| Duration | `5 seconds` |
| Aspect ratio | `16:9` |
| Resolution | `720p` |

Select this connection in Calls' **Generate Clips** interface.

### Bridge Image

Create a separate **Image Generation** connection:

| Field | Value |
|---|---|
| Name | `Bridge Image` |
| Service/source | `OpenAI` |
| Base URL | `https://bridge.s41.co/v1` |
| API key | the same private `BRIDGE_API_KEY` value |
| Model | `gpt-image-2-medium` |

The model value makes Marinara use its GPT Image request shape. Hermes remains authoritative for the actual image backend and model. **Test Connection** performs an authenticated `GET /v1/models`; it does not create a job or contact the provider. Do not enable reference images for this connection: Marinara would call `/v1/images/edits`, which is intentionally unsupported in `0.3.2`.

> Generation buttons create real provider work. Health and release verification use only invalid/no-generation requests unless a person explicitly authorizes a real generation.

## Video model catalog

Hermes' current FAL plugin advertises these IDs:

| Model ID | Tier | Notes |
|---|---|---|
| `ltx-2.3` | Cheap | Affordable motion with native audio |
| `pixverse-v6` | Cheap | Current bridge implementation; flexible 1–15 second provider surface |
| `veo3.1` | Premium | Cinematic generation and synchronized audio |
| `seedance-2.0` | Premium | Cinematic motion, audio, and lip-sync |
| `kling-v3-4k` | Premium | High-resolution output and promising image-to-video fidelity |
| `happy-horse` | Premium | Alibaba model; least documented in the current integration |

All six listed IDs are accepted in `0.3.2` and map to their actual Hermes/FAL text-to-video or image-to-video endpoints. Model-specific duration, aspect-ratio, resolution, audio, and opening-frame fields are normalized to the same capabilities Hermes advertises. PixVerse remains the production-proven default; the other families require an explicitly authorized real provider job before claiming visual-output validation. For furry-character continuity, prefer image-to-video with a canonical opening frame; `kling-v3-4k` and `seedance-2.0` are the first premium candidates to evaluate.

## Legacy ComfyUI compatibility

The bridge retains secret-prefixed ComfyUI-compatible routes for existing Marinara workflows. Only one allowlisted node may appear:

- `HermesVideoGenerate`;
- legacy `HermesFlux3Video` for migration;
- `HermesImageGenerate`.

Arbitrary ComfyUI nodes and workflows are rejected. New Calls and image connections should use the authenticated `/v1` API instead.

## Hermes Image Tool API plugin

The companion plugin lives at `plugins/image-tool-api/`. It requires a Hermes host with the generic plugin runtime contracts for `register_platform(..., binds_port=True)` and `cache_image_from_url(..., max_bytes=...)`; older hosts fail plugin enablement closed. Hermes can install it from the repository subdirectory after publication:

```bash
hermes plugins install \
  reynardtheitfox/marinara-hermes-media-bridge/plugins/image-tool-api \
  --enable
```

Enable the registered platform in the active Hermes profile:

```yaml
platforms:
  image_tool_api:
    enabled: true
    extra:
      host: 192.168.8.218
      port: 8646
      tls_cert: /opt/data/keys/image-tool/server.crt
      tls_key: /opt/data/keys/image-tool/server.key
      allowed_cidrs:
        - 192.168.8.82/32
      generation_timeout_seconds: 600
```

Keep only the dedicated bearer secret in the enabled profile's `.env`:

```dotenv
HERMES_IMAGE_TOOL_API_KEY=use-a-dedicated-high-entropy-bearer-token
```

Enable the listener in exactly one Hermes profile. Multiplex policy rejects it in secondary profiles before a duplicate bind is attempted. A non-loopback bind fails closed unless a TLS certificate/key and explicit non-universal source CIDR are configured. Keep port `8646` LAN-only, permit only the bridge host (`192.168.8.82/32`), and retain a host firewall as defense in depth. A read-only health check is safe:

```bash
curl --fail --silent \
  --cacert /path/to/hermes-image-tool-ca.crt \
  https://192.168.8.218:8646/healthz
```

Expected shape:

```json
{"status":"ok","active":0}
```

Do not probe `POST /v1/image-generate` for health: it invokes the configured provider.

## Security model

- Direct bridge port `8650` remains LAN-only. Remote access goes through the TLS proxy and its **Sai** LAN access list.
- NPM exposes only `/v1`; `/healthz`, secret-prefixed compatibility routes, and unrelated paths return `404` externally.
- All `/v1` routes require the same high-entropy bearer token before request-body parsing.
- Queue-full requests are rejected before large request bodies are consumed.
- Opening-frame uploads are fully decoded with PNG/JPEG/WebP signature, edge, area, decompression-warning, and byte limits.
- Image responses are fully decoded, normalized to PNG off the event loop, and bounded before base64 serialization.
- The bridge mounts Hermes' shared Nous OAuth directory read-only only for managed video. It never refreshes or writes OAuth state.
- The image path receives only a dedicated plugin token. The plugin confines provider files beneath `$HERMES_HOME/cache/images/` with descriptor-relative no-follow reads and stable pre/post `fstat` checks.
- The internal image hop uses certificate-verified HTTPS. The plugin allows only the bridge host's source CIDR; plaintext remote HTTP is rejected.
- Hermes URL results are materialized with its host-owned SSRF-guarded cache helper under an explicit 20 MiB per-call cap before the plugin reads them. Signed URLs are never returned to the bridge.
- The plugin admits at most eight HTTP connections, applies a 15-second TLS/header/body read deadline, and rejects cache-root symlink escapes outside the resolved profile.
- Provider calls have a finite request deadline; capacity remains reserved after a timeout until the already-started call exits, preventing timeout-based concurrency amplification. Shutdown stops admission and waits up to 30 seconds for tracked provider work before closing the listener; already-running Python work cannot be forcibly cancelled safely.
- Provider responses, signed URLs, prompts, OAuth state, bearer values, and image paths are not logged or returned in errors.
- A local job ID is supplied as the provider idempotency key.
- Restart during an ambiguous paid submission fails the job closed and never resubmits it automatically.
- The container runs as UID:GID `1000:10000`, drops capabilities after initialization, and uses a read-only root filesystem.

## Bridge environment

```dotenv
BRIDGE_URL_PREFIX=use-a-long-random-legacy-prefix
BRIDGE_API_KEY=use-a-separate-high-entropy-bearer-token
BRIDGE_DATA_DIR=/config/bridge
BRIDGE_MAX_IMAGE_BYTES=20971520
IMAGE_TOOL_URL=https://192.168.8.218:8646
IMAGE_TOOL_API_KEY=use-the-plugin-specific-bearer-token
IMAGE_TOOL_CA_CERT=/run/secrets/hermes-image-tool-ca.crt
IMAGE_TOOL_TIMEOUT_SECONDS=600
HERMES_HOME=/config/hermes
HERMES_SHARED_AUTH_DIR=/nous-shared
```

Mount the CA certificate read-only at `IMAGE_TOOL_CA_CERT`; never mount the Hermes server private key into the bridge. Keep `.env` and deployment Compose files mode `0600`. Never place real credentials in source control, documentation, screenshots, or support logs.

## Development

```bash
uv sync --dev --frozen
uv run pytest
uv run ruff check app tests
uv run ruff format --check app tests
```

Tests use fake managed queue handles plus synthetic MP4 and image payloads. They submit no provider jobs.

The plugin has an independent test project:

```bash
cd plugins/image-tool-api
uv sync --dev --frozen
uv run pytest
uv run ruff check image_tool_api tests
```

## Release and deployment

The approved v0.3 package coordinate is:

```text
ghcr.io/reynardtheitfox/marinara-hermes-media-bridge:0.3.2
```

The immediate rollback is deployed v0.3.1 at `ghcr.io/reynardtheitfox/marinara-hermes-media-bridge:v0.3.1@sha256:ab1f5a26907497dbcbafcf9a6d302913eb72f24de88cff416e2d319ea712047b`. The older video-only v0.2.4 image remains available at `ghcr.io/reynardtheitfox/flux3-video-bridge:0.2.4@sha256:63fd431e4c69d996be02f45d6d6b1161a8ed42bf9bb19e0338ec896e7d3d57d3`. Deploy v0.3.2 only after CI, security review, release publication, and digest verification; set `BRIDGE_IMAGE` to the verified `tag@sha256:digest` coordinate because Compose deliberately has no mutable image default.

The bridge container receives only the CA certificate needed to verify the plugin listener. Set `IMAGE_TOOL_CA_HOST_PATH` to that CA file on the Docker host; never mount the plugin server private key into the bridge container.

Production lifecycle changes are performed through ComposeMan on Mini. Never replace the running digest merely to test whether a build starts.

## ComposeMan migration runbook

Perform these steps in order. Do not create an image or video generation as a deployment probe.

1. **Capture the working baseline.** Export and securely retain the current ComposeMan YAML and environment without pasting secret values into tickets, chat, or logs. Record the deployed v0.3.1 image digest, the NPM proxy/access-list settings, and the existing Marinara connections. Confirm the current internal health response reports `"status":"ok"`, `"active_jobs":0`, and `"worker_running":true` before mutating anything.
2. **Prepare Hermes first.** Install the reviewed Hermes runtime contracts and `image_tool_api` plugin, configure its dedicated bearer, certificate/key, `192.168.8.82/32` source allowlist, and host firewall rule, then restart Hermes through its normal service supervisor. Verify the certificate-authenticated plugin health endpoint returns `{"status":"ok","active":0}`. Do not call its generation endpoint.
3. **Pin the release.** Publish v0.3.2, verify the registry manifest digest, and record the exact v0.3.2 `tag@sha256:` coordinate. Do not deploy a tag without its digest.
4. **Apply only through ComposeMan.** Set `BRIDGE_IMAGE` to that exact coordinate, add `IMAGE_TOOL_URL`, `IMAGE_TOOL_API_KEY`, `IMAGE_TOOL_CA_CERT`, and `IMAGE_TOOL_CA_HOST_PATH`, preserve the existing video/OAuth settings, and apply the saved stack through ComposeMan. Do not use generic Docker lifecycle controls.
5. **Validate without generation.** Require the internal bridge health response shown below, plugin health `{"status":"ok","active":0}`, external `/healthz` HTTP 404, unauthenticated `/v1/images/generations` HTTP 401, authenticated `/v1/models` HTTP 200, and an authenticated malformed image request HTTP 400. Confirm bridge `active_jobs` and plugin `active` remain zero before and after these probes.
6. **Configure Marinara last.** Preserve the existing Calls video connection unchanged. Add the separate image connection only after every check above passes, then use **Test Connection** to exercise only the static model catalog. Do not submit a real image until explicit approval is given for that one provider job.

Migration fails closed if either service is non-idle, TLS verification fails, the source allowlist is broader than intended, the deployed image is not the recorded digest, public route behavior differs, malformed requests change activity counters, or Calls video configuration changed. Restore the captured baseline rather than improvising on production.

## ComposeMan rollback runbook

1. **Stop new submissions.** Do not start image or video generations while rollback is in progress. Existing Marinara connection records may remain because v0.3.1 supports both generation routes, although its image **Test Connection** returns the known `404` fixed by v0.3.2.
2. **Drain before replacement.** Verify the bridge reports `"active_jobs":0` and the plugin reports `"active":0`. If either is nonzero, stop the rollback and investigate rather than terminating or resubmitting work.
3. **Preserve evidence.** Export and securely retain the current v0.3.2 ComposeMan YAML/environment, record its exact digest, and capture sanitized health/error output without bearer values, prompts, provider payloads, signed URLs, or OAuth data.
4. **Restore the immutable baseline through ComposeMan.** Keep the v0.3 environment, mounts, bearer, OAuth read-only mount, data path, static IP, and NPM upstream unchanged. Set only `BRIDGE_IMAGE` to `ghcr.io/reynardtheitfox/marinara-hermes-media-bridge:v0.3.1@sha256:ab1f5a26907497dbcbafcf9a6d302913eb72f24de88cff416e2d319ea712047b`, then apply through ComposeMan.
5. **Validate without generation.** Confirm ComposeMan reports the exact v0.3.1 digest, internal `/healthz` returns `{"status":"ok","active_jobs":0,"worker_running":true,"image_generation_configured":true}`, external `/healthz` remains HTTP 404, unauthenticated generation routes return HTTP 401, and authenticated malformed image/video requests return HTTP 400 without queueing work.

Rollback succeeds only when the immutable v0.3.1 digest is running, both non-generating API boundaries pass, both existing connection records remain intact, and both services remain idle. Rollback fails closed if the digest differs, a service is non-idle, internal health is unhealthy, public route behavior changes, or restoring the old image would require deleting/retrying an existing job.

The v0.2.4 video-only image remains a deep rollback option. Before using it, disable/remove the Marinara image connection, restore its archived Compose definition, and disable the `image_tool_api` plugin only after no bridge references it.

Internal bridge health check:

```bash
curl --fail --silent http://192.168.8.82:8650/healthz
```

Expected shape when the image plugin is configured:

```json
{"status":"ok","active_jobs":0,"worker_running":true,"image_generation_configured":true}
```

A healthy response verifies only local readiness. It does not prove a paid generation completed.
