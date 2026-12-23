# lmao

**Local Model Assessment Operator.** Benchmark local and API LLMs: a judge model grades answers blind against a reference, measures speed, and recommends the best fit.

Source code, documentation, and issues: https://github.com/kvitkx/lmao

## Quick start

Start the app and connect a provider ([Ollama](https://hub.docker.com/r/ollama/ollama), [llama.cpp](https://github.com/ggml-org/llama.cpp/pkgs/container/llama.cpp), or an OpenAI-compatible API) in Settings:

```bash
docker run -d --name lmao \
  -p 127.0.0.1:5000:5000 \
  --add-host=host.docker.internal:host-gateway \
  -v lmao_data:/app/data \
  kvitkx/lmao:latest
```

Open **http://localhost:5000**. Stop with `docker stop lmao`.

- **Host runtime:** connect a runtime on your host in Settings at `http://host.docker.internal:11434` (Ollama) or `http://host.docker.internal:8080` (llama.cpp). On Linux, start Ollama with `OLLAMA_HOST=0.0.0.0`.
- `--add-host` is required on Linux (Docker Desktop on macOS and Windows resolves `host.docker.internal` automatically).
- Run history, providers, and keys live in the `lmao_data` volume (`/app/data`).
- The image supports `linux/amd64` and `linux/arm64`.

## Docker Compose

```yaml
services:
  lmao:
    image: kvitkx/lmao:latest
    restart: unless-stopped
    ports:
      - "127.0.0.1:5000:5000"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    environment:
      # - OLLAMA_BASE_URL=http://host.docker.internal:11434
      # - LLAMACPP_BASE_URL=http://host.docker.internal:8080
      # - LMAO_ALLOWED_HOSTS=lmao.lan  # Required when reached via a hostname or reverse proxy
    volumes:
      - lmao_data:/app/data

volumes:
  lmao_data:
```

Start the app:

```bash
docker compose up -d
```

Open **http://localhost:5000** and connect a provider in Settings. Stop with `docker compose down` (the `lmao_data` volume keeps your history and settings).

## Tags

| Tag | Meaning |
|---|---|
| `latest` | Newest stable release |
| `X.Y` | Newest patch release of a minor version |
| `X` | Newest release of a major version (from `2.x` on) |
| `X.Y.Z` | Exact release |

See [Releases](https://github.com/kvitkx/lmao/releases). The same image digest is also on GHCR: `ghcr.io/kvitkx/lmao`.

## Verify the image

GitHub Actions builds each release for `linux/amd64` and `linux/arm64`. Trivy scans the image. GitHub attests the build. The publish step combines both platforms into one multi-arch index:

```bash
gh attestation verify oci://docker.io/kvitkx/lmao:latest --repo kvitkx/lmao
```

## Security

`lmao` is a local tool for one trusted user and has no authentication. Do not expose its port to a network (the examples bind to `127.0.0.1`). Reaching `lmao` through a hostname or reverse proxy requires `LMAO_ALLOWED_HOSTS`. See [SECURITY.md](https://github.com/kvitkx/lmao/blob/main/SECURITY.md).

## License

[MIT](https://github.com/kvitkx/lmao/blob/main/LICENSE)