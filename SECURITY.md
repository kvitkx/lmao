# Security Policy

## Supported versions

Only the latest release receives security fixes.

## Reporting a vulnerability

Do not open a public issue. Use GitHub's private reporting: open the **Security** tab and click **Report a vulnerability**. Include the version, steps to reproduce, and impact.

## Deployment and network model

`lmao` is a local tool for one trusted user and has no authentication. Anyone who can reach its port can run evaluations, read history, use connected models, and trigger requests with saved API keys.

- Compose binds `lmao` to `127.0.0.1` only, and bundled runtimes publish no ports (`make ci` enforces both). Do not expose `lmao`, Ollama (`11434`), or llama.cpp (`8080`) to a network without a reverse proxy or VPN that adds authentication.
- The production container runs as a non-root user (`appuser`).
- A request guard checks `Host` on every request (`localhost`, `127.0.0.1`, `::1` on any port) and `Origin` on state-changing requests. This blocks cross-site requests and DNS rebinding, not unauthorized network access. Set `LMAO_ALLOWED_HOSTS` (comma-separated hostnames without ports) when serving behind a hostname or reverse proxy.

## Data and secrets

- **Local judge (default):** prompts and answers stay on your machine or private network.
- **Ollama cloud models (off by default):** models ending in `-cloud` or `:cloud` send questions, criteria, references, and candidate answers to `ollama.com` through your local Ollama. `lmao` blocks this route until you confirm it.
- **Network providers (off by default):** `lmao` sends nothing—not even a model list request—until you confirm the exact address. Redirects are never followed (`allow_redirects=False`).
- **API keys:** `lmao` checks `LMAO_SECRET_<ID>`, then `LMAO_SECRETS_DIR`, then `data/secrets.json` (mode `0600`, plain text). A missing or unreadable `LMAO_SECRETS_DIR` raises an error instead of falling back to `data/secrets.json`. An absent file in a readable directory falls back to `data/secrets.json`. Ollama providers use no key and ignore these sources. Changing a provider's URL clears the key saved in `data/secrets.json`; a key from the environment or `LMAO_SECRETS_DIR` still applies to the new URL, so check the address before you confirm it. Keys never reach the browser, logs, exported project files, or run files. In the CLI, a provider defined inside a project file (not in the registry) reads its `auth.env` key only from the process environment and sends it to the URL in that file, so run only project files you trust.
- **History:** runs are stored in `data/history/` (`app_data` volume in production) as one `<id>.sqlite` file per run. `make reset` removes the production volume.

## Security invariants (for contributors and agents)

- **Untrusted model output:** render all model and provider text only via `x-text` or `x-md` (`createElement` and text nodes). Never use `innerHTML`, `outerHTML`, `insertAdjacentHTML`, or `x-html` (enforced by tests).
- **Exports:** CSV cells starting with `=`, `+`, `-`, `@`, `\t`, or `\r` are prefixed with `'`. Markdown exports wrap model answers in code fences and quote judge text.
- **No external page assets:** templates load no scripts, styles, or fonts from external hosts (enforced by tests).
- **Supply chain:** base images and GitHub Actions are pinned by digest or SHA, and dependencies are locked (`uv.lock`, `package-lock.json`). CI runs Trivy, `pip-audit`, `npm audit`, `zizmor`, and CodeQL.
- **Image and asset verification:** release images are attested with build provenance and signed keyless with [cosign](https://github.com/sigstore/cosign). GHCR signatures are stored in `ghcr.io/kvitkx/lmao/signatures` so fallback `sha256-*` tags stay out of the main image package.

```bash
gh attestation verify oci://ghcr.io/kvitkx/lmao:latest --repo kvitkx/lmao

ID=https://github.com/kvitkx/lmao/.github/workflows/release.yml@refs/heads/main
ISSUER=https://token.actions.githubusercontent.com

# Image (GHCR)
COSIGN_REPOSITORY=ghcr.io/kvitkx/lmao/signatures \
  cosign verify ghcr.io/kvitkx/lmao:latest \
    --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"

# Image (Docker Hub)
cosign verify docker.io/kvitkx/lmao:latest \
  --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"

# Assets archive
cosign verify-blob lmao-assets-vX.Y.Z.tar.gz \
  --bundle lmao-assets-vX.Y.Z.tar.gz.sigstore.json \
  --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"
```
