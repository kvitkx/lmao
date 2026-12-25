#!/usr/bin/env bash
# Interactive installer for lmao (Linux & macOS).
# Safe to run piped: curl -fsSL <url>/scripts/install.sh | bash
set -euo pipefail

TMPDIR_CLEANUP=""
cleanup() {
    if [[ -n "$TMPDIR_CLEANUP" ]]; then
        rm -rf -- "$TMPDIR_CLEANUP"
    fi
}
trap cleanup EXIT

main() {
    local repo_url="https://github.com/kvitkx/lmao.git"
    local repo_slug="kvitkx/lmao"
    local ghcr_image="ghcr.io/kvitkx/lmao:latest"
    local dockerhub_image="docker.io/kvitkx/lmao:latest"

    local mode=""
    local registry=""
    local surface=""
    local runtime=""
    local gpu=""
    local models_dir=""
    local install_dir="${HOME}/.lmao"
    local pull_model=""
    local assume_yes=0
    local dry_run=0

    usage() {
        cat <<'EOF'
Usage: install.sh [options]

Options:
  --mode <prebuilt|compose|local>        Installation mode
  --registry <ghcr|dockerhub>            Container registry (default: ghcr)
  --surface <web|cli>                    Interface to set up (default: web)
  --runtime <host|ollama|llamacpp|none>  LLM runtime option
  --gpu <0|1>                            Enable NVIDIA GPU for bundled runtime
  --models-dir <path>                    GGUF folder for llama.cpp
  --dir <path>                           Install directory (default: ~/.lmao)
  --pull-model <name>                    Pull an Ollama model after startup
  --dry-run                              Print actions without running them
  --yes, -y                              Accept recommended defaults
  --help, -h                             Show this help
EOF
    }

    log() { printf '==> %s\n' "$*"; }
    die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
    has_cmd() { command -v "$1" >/dev/null 2>&1; }

    expand_path() {
        local p="${1/#\~/$HOME}"
        [[ "$p" == /* ]] || p="$PWD/$p"
        printf '%s' "$p"
    }

    probe_url() {
        local url="$1"
        if has_cmd curl; then
            curl -fsS --max-time 2 "$url" >/dev/null 2>&1
        elif has_cmd wget; then
            wget -q --timeout=2 -O /dev/null "$url" >/dev/null 2>&1
        else
            return 1
        fi
    }

    can_prompt() {
        [[ "$assume_yes" != 1 ]] && { : </dev/tty; } 2>/dev/null
    }

    prompt_line() {
        local prompt="$1"
        local default="${2:-}"
        local reply=""
        if ! can_prompt; then
            printf '%s' "$default"
            return
        fi
        if [[ -n "$default" ]]; then
            printf '%s [%s]: ' "$prompt" "$default" >/dev/tty
        else
            printf '%s: ' "$prompt" >/dev/tty
        fi
        IFS= read -r reply </dev/tty || true
        printf '%s' "${reply:-$default}"
    }

    prompt_choice() {
        local label="$1"
        local default="$2"
        shift 2
        local reply v
        while true; do
            reply="$(prompt_line "$label" "$default")"
            for v in "$@"; do
                if [[ "$reply" == "$v" ]]; then
                    printf '%s' "$reply"
                    return 0
                fi
            done
            printf 'Invalid choice: %s. Please try again.
' "$reply" >/dev/tty
        done
    }

    run_cmd() {
        if [[ "$dry_run" == 1 ]]; then
            printf '[dry-run] %s\n' "$*"
            return 0
        fi
        "$@" </dev/null
    }

    need_val() {
        [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || die "Option $1 requires a value."
    }

    resolve_latest_tag() {
        local tag
        tag="$(curl -fsSL "https://api.github.com/repos/${repo_slug}/releases/latest" \
            | sed -nE 's/.*"tag_name":[[:space:]]*"([^"]+)".*/\1/p' | head -n 1)" \
            || die "Failed to query the latest stable GitHub release."
        [[ -n "$tag" ]] || die "Could not determine latest stable GitHub Release tag."
        printf '%s' "$tag"
    }

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --mode) need_val "$@"; mode="$2"; shift 2 ;;
            --registry) need_val "$@"; registry="$2"; shift 2 ;;
            --surface) need_val "$@"; surface="$2"; shift 2 ;;
            --runtime) need_val "$@"; runtime="$2"; shift 2 ;;
            --gpu) need_val "$@"; gpu="$2"; shift 2 ;;
            --models-dir) need_val "$@"; models_dir="$2"; shift 2 ;;
            --dir) need_val "$@"; install_dir="$2"; shift 2 ;;
            --pull-model) need_val "$@"; pull_model="$2"; shift 2 ;;
            --dry-run) dry_run=1; shift ;;
            --yes|-y) assume_yes=1; shift ;;
            --help|-h) usage; exit 0 ;;
            *) die "Unknown option: $1 (use --help)" ;;
        esac
    done

    case "$mode" in ""|prebuilt|compose|local) ;; *) die "Invalid --mode: $mode" ;; esac
    case "$registry" in ""|ghcr|dockerhub) ;; *) die "Invalid --registry: $registry" ;; esac
    case "$surface" in ""|web|cli) ;; *) die "Invalid --surface: $surface" ;; esac
    case "$runtime" in ""|host|ollama|llamacpp|none) ;; *) die "Invalid --runtime: $runtime" ;; esac
    case "$gpu" in ""|0|1) ;; *) die "Invalid --gpu: $gpu" ;; esac

    local os arch
    os="$(uname -s | tr '[:upper:]' '[:lower:]')"
    arch="$(uname -m)"
    case "$os" in
        linux|darwin) ;;
        mingw*|msys*|cygwin*) die "Detected Windows shell ($os). Run scripts/install.ps1 in PowerShell instead." ;;
        *) die "Unsupported OS: $os" ;;
    esac

    local has_docker=0 has_compose=0 has_gpu=0 has_host_ollama=0 has_host_llamacpp=0
    local has_git=0 has_make=0 has_uv=0 has_python=0 docker_installed=0

    if has_cmd docker; then
        docker_installed=1
        if docker info >/dev/null 2>&1; then
            has_docker=1
            docker compose version >/dev/null 2>&1 && has_compose=1
        fi
    fi
    if [[ "$has_docker" == 1 ]] && has_cmd nvidia-smi && nvidia-smi >/dev/null 2>&1; then
        grep -q '"nvidia"' <<<"$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)" && has_gpu=1
    fi
    probe_url "http://127.0.0.1:11434/api/tags" && has_host_ollama=1
    probe_url "http://127.0.0.1:8080/health" && has_host_llamacpp=1
    has_cmd git && has_git=1
    has_cmd make && has_make=1
    has_cmd uv && has_uv=1
    has_cmd python3 && has_python=1

    log "Detected environment"
    printf '  OS/Arch:     %s (%s)\n' "$os" "$arch"
    printf '  Docker:      %s (Compose v2: %s)\n' "$([[ $has_docker == 1 ]] && echo yes || echo no)" "$([[ $has_compose == 1 ]] && echo yes || echo no)"
    if [[ "$docker_installed" == 1 && "$has_docker" == 0 ]]; then
        printf '  Hint:        Docker is installed but not reachable (is it running, and are you in the docker group?)\n'
    fi
    printf '  NVIDIA GPU:  %s\n' "$([[ $has_gpu == 1 ]] && echo yes || echo no)"
    printf '  Host Ollama: %s | Host llama.cpp: %s\n' "$([[ $has_host_ollama == 1 ]] && echo running || echo no)" "$([[ $has_host_llamacpp == 1 ]] && echo running || echo no)"
    printf '  Tools:       git=%s make=%s uv=%s python3=%s\n' "$has_git" "$has_make" "$has_uv" "$has_python"
    printf '\n'

    local recommended_mode="prebuilt"
    if [[ "$has_docker" == 1 && "$has_host_ollama" == 0 && "$has_compose" == 1 && "$has_git" == 1 && "$has_make" == 1 ]]; then
        recommended_mode="compose"
    elif [[ "$has_docker" == 0 && "$has_uv" == 1 ]]; then
        recommended_mode="local"
    fi

    if [[ -z "$mode" ]]; then
        if can_prompt; then
            printf 'Choose installation mode (recommended: %s):\n' "$recommended_mode" >/dev/tty
            printf '  1) prebuilt — Run ready multi-arch Docker image (no clone)\n' >/dev/tty
            printf '  2) compose  — Clone repo and run via Docker Compose (make)\n' >/dev/tty
            printf '  3) local    — Clone repo and run locally with uv (no Docker)\n' >/dev/tty
            local default_num=1 choice
            [[ "$recommended_mode" == "compose" ]] && default_num=2
            [[ "$recommended_mode" == "local" ]] && default_num=3
            choice="$(prompt_choice "Select [1-3]" "$default_num" 1 2 3 prebuilt compose local)"
            case "$choice" in
                1|prebuilt) mode="prebuilt" ;;
                2|compose) mode="compose" ;;
                3|local) mode="local" ;;
            esac
        else
            mode="$recommended_mode"
        fi
    fi

    if [[ -z "$surface" ]]; then
        if can_prompt; then
            printf 'Interface:
' >/dev/tty
            printf '  1) web — Browser UI on http://127.0.0.1:2866 (default)
' >/dev/tty
            printf '  2) cli — Headless CLI runner
' >/dev/tty
            local s_choice
            s_choice="$(prompt_choice "Select [1-2]" "1" 1 2 web cli)"
            case "$s_choice" in
                1|web) surface="web" ;;
                2|cli) surface="cli" ;;
            esac
        else
            surface="web"
        fi
    fi

    if [[ "$mode" == "prebuilt" && -z "$registry" ]]; then
        if can_prompt; then
            printf 'Container registry:\n' >/dev/tty
            printf '  1) ghcr      — %s (default)\n' "$ghcr_image" >/dev/tty
            printf '  2) dockerhub — %s (fallback)\n' "$dockerhub_image" >/dev/tty
            local r_choice
            r_choice="$(prompt_choice "Select [1-2]" "1" 1 2 ghcr dockerhub)"
            case "$r_choice" in
                1|ghcr) registry="ghcr" ;;
                2|dockerhub) registry="dockerhub" ;;
            esac
        else
            registry="ghcr"
        fi
    fi
    registry="${registry:-ghcr}"
    local image="$ghcr_image"
    [[ "$registry" == "dockerhub" ]] && image="$dockerhub_image"

    if [[ "$mode" != "prebuilt" ]]; then
        if can_prompt; then
            install_dir="$(prompt_line "Install directory" "$install_dir")"
        fi
        install_dir="$(expand_path "$install_dir")"
    fi

    if [[ "$mode" == "compose" && -z "$runtime" ]]; then
        local default_rt="none"
        [[ "$has_host_ollama" == 1 || "$has_host_llamacpp" == 1 ]] && default_rt="host"
        if can_prompt; then
            printf 'LLM runtime:
' >/dev/tty
            printf '  1) host     — Use Ollama or llama.cpp running on host
' >/dev/tty
            printf '  2) ollama   — Start bundled Ollama container
' >/dev/tty
            printf '  3) llamacpp — Start bundled llama.cpp container
' >/dev/tty
            printf '  4) none     — Configure providers later in Settings
' >/dev/tty
            local rt_def=4 rt_choice
            [[ "$default_rt" == "host" ]] && rt_def=1
            rt_choice="$(prompt_choice "Select [1-4]" "$rt_def" 1 2 3 4 host ollama llamacpp none)"
            case "$rt_choice" in
                1|host) runtime="host" ;;
                2|ollama) runtime="ollama" ;;
                3|llamacpp) runtime="llamacpp" ;;
                4|none) runtime="none" ;;
            esac
        else
            runtime="$default_rt"
        fi
    fi
    runtime="${runtime:-none}"

    if [[ "$mode" == "compose" && ( "$runtime" == "ollama" || "$runtime" == "llamacpp" ) ]]; then
        if [[ -z "$gpu" ]]; then
            if can_prompt; then
                gpu="$(prompt_choice "Enable NVIDIA GPU? (0/1)" "$has_gpu" 0 1)"
            else
                gpu="$has_gpu"
            fi
        fi
        case "$gpu" in 0|1) ;; *) die "Invalid GPU value: $gpu (use 0 or 1)" ;; esac
        if [[ "$runtime" == "llamacpp" && -z "$models_dir" ]]; then
            models_dir="$(prompt_line "Path to GGUF models directory" "")"
            [[ -n "$models_dir" ]] || die "--models-dir is required for llama.cpp"
        fi
        if [[ "$runtime" == "ollama" && -z "$pull_model" ]] && can_prompt; then
            pull_model="$(prompt_line "Ollama model to pull now (blank to skip)" "")"
        fi
    fi
    [[ -n "$models_dir" ]] && models_dir="$(expand_path "$models_dir")"

    sync_repo_tag() {
        local tag="$1"
        if [[ -d "${install_dir}/.git" ]]; then
            if [[ "$dry_run" != 1 && -n "$(git -C "$install_dir" status --porcelain --untracked-files=no)" ]]; then
                die "${install_dir} has local changes; commit/stash them or choose another --dir."
            fi
            log "Checking out ${tag} in ${install_dir}"
            run_cmd git -C "$install_dir" fetch --depth 1 origin "refs/tags/${tag}:refs/tags/${tag}"
            run_cmd git -C "$install_dir" checkout --detach "$tag"
        else
            log "Cloning ${repo_url} (${tag}) into ${install_dir}"
            run_cmd git clone --branch "$tag" --depth 1 "$repo_url" "$install_dir"
        fi
    }

    download_prebuilt_assets() {
        local tag="$1"
        if [[ "$dry_run" == 1 ]]; then
            printf '[dry-run] Fetch lmao-assets-%s.tar.gz, verify SHA-256, replace %s/static\n' "$tag" "$install_dir"
            return 0
        fi
        has_cmd curl || die "curl is required to download prebuilt static assets."
        has_cmd tar || die "tar is required to extract prebuilt static assets."
        if ! has_cmd sha256sum && ! has_cmd shasum; then
            die "sha256sum or shasum is required to verify asset checksums."
        fi

        local archive_url="https://github.com/${repo_slug}/releases/download/${tag}/lmao-assets-${tag}.tar.gz"
        local sum_url="${archive_url}.sha256"
        local tmpdir expected actual stage_static
        tmpdir="$(mktemp -d)"
        TMPDIR_CLEANUP="$tmpdir"

        log "Downloading prebuilt frontend assets (${tag})"
        curl -fsSL "$archive_url" -o "${tmpdir}/assets.tar.gz" \
            || die "Failed to download ${archive_url}."
        curl -fsSL "$sum_url" -o "${tmpdir}/assets.tar.gz.sha256" \
            || die "Missing checksum file ${sum_url}; aborting."

        expected="$(awk '{print $1}' "${tmpdir}/assets.tar.gz.sha256")"
        if has_cmd sha256sum; then
            actual="$(sha256sum "${tmpdir}/assets.tar.gz" | awk '{print $1}')"
        else
            actual="$(shasum -a 256 "${tmpdir}/assets.tar.gz" | awk '{print $1}')"
        fi
        [[ "$expected" == "$actual" ]] || die "SHA-256 mismatch for lmao-assets-${tag}.tar.gz"
        log "SHA-256 verified."

        stage_static="${tmpdir}/static"
        mkdir -p "$stage_static"
        tar -xzf "${tmpdir}/assets.tar.gz" -C "$stage_static"
        mkdir -p "${install_dir}/static"
        # Replace generated subdirs without touching tracked static/css/input.css or static/favicon.svg.
        local sub copied=0
        for sub in css js vendor fonts; do
            if [[ -e "${stage_static}/${sub}" ]]; then
                mkdir -p "${install_dir}/static/${sub}"
                cp -R "${stage_static}/${sub}/." "${install_dir}/static/${sub}/"
                copied=1
            fi
        done
        [[ "$copied" == 1 ]] || die "Unexpected asset archive layout (expected css/, js/, ... at root)."
    }

    case "$mode" in
        prebuilt)
            if [[ "$has_docker" != 1 && "$dry_run" != 1 ]]; then
                die "Docker is required for prebuilt mode. Install Docker: https://docs.docker.com/get-docker/"
            fi
            log "Pulling ${image} (multi-arch: Docker picks amd64/arm64 automatically)"
            run_cmd docker pull "$image"

            local host_flag=()
            [[ "$os" == "linux" ]] && host_flag=(--add-host=host.docker.internal:host-gateway)

            if [[ "$surface" == "web" ]]; then
                if [[ "$dry_run" == 1 ]]; then
                    printf '[dry-run] Replace existing lmao container if present (preserving volume lmao_data)\n'
                elif docker container inspect lmao >/dev/null 2>&1; then
                    local owner
                    owner="$(docker container inspect -f '{{ index .Config.Labels "io.github.kvitkx.lmao.installer" }}' lmao 2>/dev/null || true)"
                    [[ -n "$owner" ]] || die "A container named 'lmao' exists but was not created by this installer; remove it manually."
                    log "Replacing existing 'lmao' container (data volume lmao_data is preserved)"
                    run_cmd docker rm -f lmao
                fi
                log "Starting lmao web UI on http://127.0.0.1:2866"
                run_cmd docker run -d --name lmao --label io.github.kvitkx.lmao.installer=1 --restart unless-stopped \
                    -p 127.0.0.1:2866:5000 \
                    -v lmao_data:/app/data \
                    ${host_flag[@]+"${host_flag[@]}"} \
                    "$image"
                log "Open http://127.0.0.1:2866"
            else
                log "Run the headless CLI with:"
                # shellcheck disable=SC2016
                printf '  docker run --rm -v "$PWD:/work" -w /work -u "$(id -u):$(id -g)" -e LMAO_DATA_DIR=/work/data %s%s python cli.py --help\n' \
                    "${host_flag[*]:+${host_flag[*]} }" "$image"
            fi
            if [[ "$has_host_ollama" == 1 && "$os" == "linux" ]]; then
                log "Tip: bind host Ollama to the Docker bridge address (or firewall port 11434 — Ollama has no auth) and connect http://host.docker.internal:11434 in Settings."
            fi
            ;;

        compose)
            if [[ "$dry_run" != 1 ]] && { [[ "$has_git" != 1 ]] || [[ "$has_make" != 1 ]] || [[ "$has_compose" != 1 ]]; }; then
                die "git, make, and Docker Compose v2 are required for compose mode."
            fi
            local tag="<latest-tag>"
            [[ "$dry_run" != 1 ]] && tag="$(resolve_latest_tag)"
            sync_repo_tag "$tag"

            local compose_rt="$runtime"
            [[ "$compose_rt" == "host" ]] && compose_rt="none"
            local make_args=(ENV=prod "RUNTIME=${compose_rt}" "GPU=${gpu:-0}")
            [[ -n "$models_dir" ]] && make_args+=("MODELS_DIR=${models_dir}")

            if [[ "$surface" == "web" ]]; then
                log "Starting lmao with Docker Compose (${make_args[*]})"
                run_cmd make -C "$install_dir" up "${make_args[@]}"
                if [[ "$compose_rt" == "ollama" && -n "$pull_model" ]]; then
                    log "Pulling Ollama model ${pull_model}"
                    run_cmd make -C "$install_dir" pull "${make_args[@]}" "MODEL=${pull_model}"
                fi
                log "Open http://127.0.0.1:2866"
                log "Note: compose mode stores data in Docker volume 'lmao-prod_app_data' (separate from prebuilt's 'lmao_data')."
            else
                log "Run the headless CLI with:"
                printf '  make -C %q up-cli %s ARGS="validate project.jsonl"\n' "$install_dir" "${make_args[*]}"
            fi
            ;;

        local)
            if [[ "$dry_run" != 1 ]] && { [[ "$has_git" != 1 ]] || [[ "$has_uv" != 1 ]]; }; then
                die "git and uv are required for local mode. Install uv: https://docs.astral.sh/uv/"
            fi
            local tag="<latest-tag>"
            [[ "$dry_run" != 1 ]] && tag="$(resolve_latest_tag)"
            sync_repo_tag "$tag"
            download_prebuilt_assets "$tag"
            log "Installing locked Python dependencies with uv"
            run_cmd uv sync --locked --no-dev --project "$install_dir"

            if [[ "$surface" == "web" ]]; then
                log "Start the web UI with:"
                printf '  cd %q && uv run --locked --no-dev flask --app app run --port 2866\n' "$install_dir"
            else
                log "Run the headless CLI with:"
                printf '  cd %q && uv run --locked --no-dev python cli.py --help\n' "$install_dir"
            fi
            ;;
    esac
}

main "$@"
