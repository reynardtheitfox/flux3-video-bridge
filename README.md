# Nous FLUX 3 Video Bridge

A narrow LAN sidecar that translates Marinara Engine's local ComfyUI video protocol (and an OpenRouter-like `/v1/videos` API) into the Nous-managed FLUX 3 Tool Gateway used by Hermes Agent.

## Security model

- The ComfyUI facade is hidden behind a random URL prefix because Marinara does not send an API key to local ComfyUI.
- OpenRouter-like endpoints require a constant-time checked bearer token.
- The container receives no copied static Nous credential or refresh token. It mounts only the dedicated `shared/nous-oauth` directory read-only, takes Hermes' shared lock, and reads the current access token for every gateway call. Hermes remains the sole refresh authority.
- Inputs are limited to PNG/JPEG/WebP, 10 MiB, and sanitized generated filenames.
- Results must be MP4, are capped at 200 MiB, and expire after 48 hours.
- One worker serializes generations; queue capacity defaults to five.
- No access logs, prompts, bearer tokens, signed URLs, or OAuth tokens are logged.
- Deploy only on LAN; do not publish port 8650 through Nginx Proxy Manager.

## Marinara configuration

Create a **Video Generation** connection:

- Service: `ComfyUI`
- Base URL: `http://192.168.8.82:8650/<BRIDGE_URL_PREFIX>`
- Model: `flux-3`
- Resolution: `720p`
- Duration: `5`–`20` seconds
- Workflow: paste [`marinara-workflow.json`](marinara-workflow.json)

The workflow uses `%reference_image_name%`, so scene/gallery image-to-video uploads the literal opening frame. Text-only requests are also accepted when no image is supplied.

## Routes

- `GET /healthz`
- `POST /<prefix>/upload/image`
- `POST /<prefix>/prompt`
- `GET /<prefix>/history/{job_id}`
- `GET /<prefix>/view?...`
- `POST /v1/videos` (bearer auth)
- `GET /v1/videos/{job_id}` (bearer auth)
- `GET /v1/videos/{job_id}/content` (bearer auth)

## Deployment

1. Copy `.env.example` to `.env` and generate two independent URL-safe random values of at least 24 characters.
2. Create `/mnt/cache/appdata/hermes-agent/shared/nous-oauth`, move `nous_auth.json` and `nous_auth.lock` into it, and set `HERMES_SHARED_AUTH_DIR=/opt/data/shared/nous-oauth` on the main Hermes container. Hermes owns refresh and keeps the access token current.
3. Mount only that OAuth directory read-only at `/nous-shared`; bridge startup rejects unexpected files and symlinks in it.
4. Deploy `docker-compose.yml` on Mini's external `br0` network.
5. Confirm `192.168.8.82` remains free immediately before deployment.
6. Verify `http://192.168.8.82:8650/healthz` from Tower/Marinara.

## Development

```bash
uv sync --dev
uv run pytest
uv run ruff check app tests
```

The Docker image is based on a digest-pinned Hermes Agent image and runs Uvicorn as the unprivileged `hermes` account with UID/GID `1000:10000`. UID 1000 intentionally matches the Hermes Agent process that owns the rotating, owner-only (`0600`) OAuth files; the bridge receives that directory read-only and cannot refresh or modify credentials.

For Marinara video connections, the secret-prefixed compatibility surface also provides read-only ComfyUI discovery metadata (`system_stats` and the three loader `object_info` routes Marinara queries). These endpoints advertise only the synthetic `flux3-video` selector and do not enable arbitrary ComfyUI nodes or workflow execution.

Marinara's built-in Test Video request has no reference image. The shipped workflow keeps `%reference_image_name%` for normal image-to-video requests; when Marinara leaves that exact placeholder unresolved, the bridge treats it as absent and safely selects text-to-video instead.
