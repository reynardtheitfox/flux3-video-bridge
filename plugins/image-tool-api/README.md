# Hermes Image Tool API plugin

A narrow Hermes platform plugin used by the media bridge. It exposes one bearer-authenticated HTTPS endpoint that dispatches the active profile's registered `image_generate` tool through Hermes' public plugin API.

It is not a general Hermes tool API and does not expose provider credentials, OAuth state, arbitrary tools, image edits, or client-supplied URLs.

## API

```text
GET  /healthz
POST /v1/image-generate
```

Request:

```json
{
  "prompt": "An anthropomorphic arctic fox beneath the stars",
  "aspect_ratio": "landscape"
}
```

Authenticated response: bounded PNG, JPEG, or WebP bytes. The media bridge performs a complete decode and normalizes the public OpenAI-compatible response to PNG.

## Installation

Install directly from the plugin subdirectory of the media-bridge repository:

```bash
hermes plugins install \
  reynardtheitfox/marinara-hermes-media-bridge/plugins/image-tool-api \
  --enable
```

The current Hermes installer accepts Git URLs or `owner/repository[/subdirectory]`; it does not accept an ordinary local filesystem path. The host must include the generic plugin runtime contracts for `register_platform(..., binds_port=True)` and `cache_image_from_url(..., max_bytes=...)`. Enablement fails closed on an older host rather than silently starting an unguarded listener or an uncapped materializer.

### Upgrade from the original `image-tool-api-platform` manifest

The initial manifest used hyphens in its plugin identity while the adapter registers the platform as `image_tool_api`. Hermes derives a lazy platform loader by removing the `-platform` suffix, so an in-place update requires a coordinated enablement migration before the next restart.

Back up the current Hermes configuration and both installed manifests first. Then install the corrected manifests and, **before restarting Hermes**, enable the corrected identity with the list-aware plugin command:

```bash
hermes plugins enable image_tool_api-platform
hermes config check
hermes plugins list --plain --no-bundled
```

Do not use `hermes config set plugins.enabled` for this migration: Hermes releases differ in how that command coerces JSON-looking strings, and a scalar value would invalidate the plugin allow-list. `hermes plugins enable` performs the supported list-aware update and preserves every unrelated enabled plugin.

The running gateway retains its already-loaded plugin state while these disk changes are staged. If the enable or config check fails, restore the old manifests and do not restart. After success, keep both identities in `plugins.enabled` throughout the rollback window: the corrected manifest uses `image_tool_api-platform`, while the previous manifest uses `image-tool-api-platform`. The unused entry is inert, and retaining both makes either manifest version restart-safe. Remove the obsolete identity only after the old plugin rollback has been retired.

Enable this platform in exactly one profile. Hermes' multiplex policy rejects the listener in secondary profiles before any duplicate bind is attempted.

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

Keep the bearer secret in that profile's `.env`, not in YAML:

```dotenv
HERMES_IMAGE_TOOL_API_KEY=use-a-dedicated-high-entropy-bearer-token
```

The corresponding CA certificate—not the server private key—is mounted read-only into the bridge. Configure the bridge with:

```dotenv
IMAGE_TOOL_URL=https://192.168.8.218:8646
IMAGE_TOOL_CA_CERT=/run/secrets/hermes-image-tool-ca.crt
```

A non-loopback bind fails configuration unless both the TLS certificate/key and at least one explicit, non-universal source CIDR are present. Production should allow only the bridge host (`192.168.8.82/32`), with a host firewall as defense in depth. Loopback HTTP remains available for local development only.

## Safety properties

- Source-IP authorization runs before route, authentication, or body processing.
- Bearer authentication runs before JSON body processing.
- Bearer tokens shorter than 32 characters fail configuration.
- Request bodies are capped at 96 KiB, enough for a 20,000-character UTF-8 prompt.
- Prompts are capped at 20,000 characters.
- Aspect ratio is restricted to `landscape`, `square`, or `portrait`.
- At most one provider call runs at a time; overload receives HTTP 429.
- Provider requests have a finite deadline. A timeout receives HTTP 504, while capacity remains reserved until the already-started provider call actually exits.
- At most eight connections are admitted at once, and a slot is reserved before any TLS work. TLS handshakes run in admitted request workers rather than the accept loop, so a silent peer cannot serialize listener admission. Excess TLS connections are closed before a handshake; excess development-only HTTP connections receive HTTP 503.
- TLS handshakes, request headers, and request bodies have a 15-second socket read deadline.
- Gateway shutdown stops admission, waits up to 30 seconds for tracked provider work, closes the listener even if the drain expires, and logs only the remaining job count. Python cannot safely cancel an already-running provider call; after an expired drain it may continue only until it exits or the process terminates.
- `image_generate` is invoked only through `PluginContext.dispatch_tool`; no arbitrary tool name is accepted.
- URL results are materialized with Hermes' host-owned, SSRF-guarded `cache_image_from_url` helper under an explicit 20 MiB per-call cap before bytes cross the service boundary.
- Local and materialized results must resolve beneath the active profile's `$HERMES_HOME/cache/images/`; a cache-root symlink that escapes the resolved profile is rejected at startup.
- Every path component is opened relative to directory descriptors with no-follow semantics.
- The final entry is opened nonblocking, validated as a regular file, read from the same descriptor, capped at 20 MiB, and checked with a second `fstat` to reject concurrent mutation.
- Only PNG, JPEG, and WebP signatures are returned; the bridge remains the full image decode/normalization boundary.
- Provider exception text, local paths, signed URLs, prompts, tokens, and OAuth data are never returned to clients.
- Provider artifacts remain governed by Hermes' existing image-cache retention; the plugin creates no separate persistent store.

## Verification

```bash
uv sync --dev --frozen
uv run pytest
uv run ruff check image_tool_api tests
uv run ruff format --check image_tool_api tests
uv build
```

Tests use fake `image_generate` handlers and local synthetic image bytes. They do not invoke a provider.

A health request is non-generating:

```bash
curl --fail --silent \
  --cacert /path/to/hermes-image-tool-ca.crt \
  https://192.168.8.218:8646/healthz
```

Expected response:

```json
{"status":"ok","active":0}
```

Do not use `POST /v1/image-generate` as a health probe; it creates real provider work.
