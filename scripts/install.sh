#!/usr/bin/env bash
# Interactive installer for lmao (Linux & macOS).
# Safe to run piped: curl -fsSL <url>/scripts/install.sh | bash
set -euo pipefail
umask 077

TMPDIR_CLEANUP=""
CURSOR_HIDDEN=0
cleanup() {
    if [[ "$CURSOR_HIDDEN" == 1 ]]; then
        printf '\033[?25h' >/dev/tty 2>/dev/null || true
        CURSOR_HIDDEN=0
    fi
    if [[ -n "$TMPDIR_CLEANUP" ]]; then
        rm -rf -- "$TMPDIR_CLEANUP"
        TMPDIR_CLEANUP=""
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

main() {
    local repo_url="https://github.com/kvitkx/lmao.git"
    local repo_slug="kvitkx/lmao"
    local dockerhub_image="docker.io/kvitkx/lmao:latest"
    local ghcr_image="ghcr.io/kvitkx/lmao:latest"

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
  --registry <dockerhub|ghcr>            Container registry (default: dockerhub)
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
            curl -fsS --connect-timeout 1 --max-time 1 "$url" >/dev/null 2>&1
        elif has_cmd wget; then
            wget -q --timeout=1 -O /dev/null "$url" >/dev/null 2>&1
        else
            return 1
        fi
    }

    curl_secure() {
        curl -fsSL \
            --proto '=https' --tlsv1.2 \
            --connect-timeout 10 --max-time 60 \
            --retry 3 --retry-delay 1 --retry-all-errors \
            "$@"
    }

    can_prompt() {
        [[ "$assume_yes" != 1 ]] && { : </dev/tty; } 2>/dev/null
    }

    use_color() {
        [[ -z "${NO_COLOR:-}" && "${TERM:-dumb}" != "dumb" ]]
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

    # Interactive arrow-key selector (bash 3.2+).
    # Usage: MENU_RESULT="" ; menu_select "Title" default_index allow_back "opt1" "opt2" ...
    # Returns 0 on confirm (sets MENU_RESULT to 0-based index), 2 on back (← / b).
    BREADCRUMB=""
    MENU_RESULT=0
    menu_select() {
        local title="$1"
        local selected="$2"
        local allow_back="$3"
        shift 3
        local count=$#
        local items=("$@")
        local i key seq first_draw=1
        local total_lines=$((count + 3))
        local hi_on="" hi_off="" dim_on="" dim_off=""

        if use_color; then
            hi_on=$'\033[1;36m'
            hi_off=$'\033[0m'
            dim_on=$'\033[2m'
            dim_off=$'\033[0m'
        fi

        local hint="↑/↓ move"
        [[ "$allow_back" == 1 ]] && hint="${hint} · ←/b back"
        hint="${hint} · →/Enter confirm · q/Ctrl+C quit"

        CURSOR_HIDDEN=1
        printf '\033[?25l' >/dev/tty
        while true; do
            if [[ "$first_draw" == 0 ]]; then
                printf '\033[%dA\033[J' "$total_lines" >/dev/tty
            fi
            first_draw=0

            if [[ -n "$BREADCRUMB" ]]; then
                printf '%s%s%s\n' "$dim_on" "$BREADCRUMB" "$dim_off" >/dev/tty
            else
                printf '\n' >/dev/tty
            fi
            printf '%s\n' "$title" >/dev/tty
            for (( i = 0; i < count; i++ )); do
                if [[ "$i" == "$selected" ]]; then
                    printf '  %s> %s%s\n' "$hi_on" "${items[$i]}" "$hi_off" >/dev/tty
                else
                    printf '    %s\n' "${items[$i]}" >/dev/tty
                fi
            done
            printf '  %s%s%s\n' "$dim_on" "$hint" "$dim_off" >/dev/tty

            IFS= read -rsn1 key </dev/tty || { CURSOR_HIDDEN=0; printf '\033[?25h' >/dev/tty; exit 130; }
            case "$key" in
                "")
                    printf '\033[%dA\033[J' "$total_lines" >/dev/tty
                    CURSOR_HIDDEN=0
                    printf '\033[?25h' >/dev/tty
                    MENU_RESULT="$selected"
                    return 0
                    ;;
                k|K)
                    selected=$(((selected - 1 + count) % count))
                    ;;
                j|J)
                    selected=$(((selected + 1) % count))
                    ;;
                b|B)
                    if [[ "$allow_back" == 1 ]]; then
                        printf '\033[%dA\033[J' "$total_lines" >/dev/tty
                        CURSOR_HIDDEN=0
                        printf '\033[?25h' >/dev/tty
                        return 2
                    fi
                    ;;
                q|Q)
                    printf '\033[%dA\033[J' "$total_lines" >/dev/tty
                    CURSOR_HIDDEN=0
                    printf '\033[?25h' >/dev/tty
                    exit 0
                    ;;
                $'\033')
                    IFS= read -rsn2 -t 1 seq </dev/tty || seq=""
                    case "$seq" in
                        "[A"|"OA") selected=$(((selected - 1 + count) % count)) ;;
                        "[B"|"OB") selected=$(((selected + 1) % count)) ;;
                        "[C"|"OC")
                            printf '\033[%dA\033[J' "$total_lines" >/dev/tty
                            CURSOR_HIDDEN=0
                            printf '\033[?25h' >/dev/tty
                            MENU_RESULT="$selected"
                            return 0
                            ;;
                        "[D"|"OD")
                            if [[ "$allow_back" == 1 ]]; then
                                printf '\033[%dA\033[J' "$total_lines" >/dev/tty
                                CURSOR_HIDDEN=0
                                printf '\033[?25h' >/dev/tty
                                return 2
                            fi
                            ;;
                    esac
                    ;;
            esac
        done
    }

    # Single-line interactive prompt that handles Backspace, Enter (confirm),
    # and ← (back when empty) without leaking raw ANSI escape sequences.
    # Returns 0 (sets PROMPT_RESULT) or 2 (back).
    PROMPT_RESULT=""
    prompt_line_nav() {
        local label="$1"
        local default="$2"
        local buf="" ch seq dim_on="" dim_off=""
        if use_color; then
            dim_on=$'\033[2m'
            dim_off=$'\033[0m'
        fi
        local prompt_prefix="${label}"
        [[ -n "$default" ]] && prompt_prefix="${label} [${default}]"
        prompt_prefix="${prompt_prefix}: "

        local up_bc=""
        if [[ -n "$BREADCRUMB" ]]; then
            printf '%s%s%s\n' "$dim_on" "$BREADCRUMB" "$dim_off" >/dev/tty
            up_bc=$'\033[1A'
        fi
        printf '%s\n  %s← back (when empty) · →/Enter confirm · Ctrl+C quit%s\033[1A\r%s' \
            "$prompt_prefix" "$dim_on" "$dim_off" "$prompt_prefix" >/dev/tty
        while true; do
            IFS= read -rsn1 ch </dev/tty || { printf '\r%s\033[J' "$up_bc" >/dev/tty; exit 130; }
            case "$ch" in
                "")
                    printf '\r%s\033[J' "$up_bc" >/dev/tty
                    PROMPT_RESULT="${buf:-$default}"
                    return 0
                    ;;
                $'\x7f'|$'\b')
                    if [[ -n "$buf" ]]; then
                        buf="${buf%?}"
                        printf '\r\033[2K%s%s' "$prompt_prefix" "$buf" >/dev/tty
                    fi
                    ;;
                $'\033')
                    IFS= read -rsn2 -t 1 seq </dev/tty || seq=""
                    case "$seq" in
                        "[D"|"OD")
                            if [[ -z "$buf" ]]; then
                                printf '\r%s\033[J' "$up_bc" >/dev/tty
                                return 2
                            fi
                            ;;
                        "[C"|"OC")
                            printf '\r%s\033[J' "$up_bc" >/dev/tty
                            PROMPT_RESULT="${buf:-$default}"
                            return 0
                            ;;
                    esac
                    ;;
                *)
                    # Ignore other control chars
                    if [[ "$ch" != $'\x01' && "$ch" != $'\x04' ]]; then
                        buf="${buf}${ch}"
                        printf '%s' "$ch" >/dev/tty
                    fi
                    ;;
            esac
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
        local api_url="https://api.github.com/repos/${repo_slug}/releases/latest"
        local body tag=""
        body="$(curl_secure -H "Accept: application/vnd.github+json" "$api_url")" \
            || die "Failed to query the latest stable GitHub release."
        if has_cmd jq; then
            tag="$(printf '%s' "$body" | jq -r '.tag_name // empty')"
        elif has_cmd python3; then
            tag="$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("tag_name",""))' 2>/dev/null || true)"
        else
            tag="$(printf '%s' "$body" | sed -nE 's/.*"tag_name":[[:space:]]*"([^"]+)".*/\1/p' | head -n 1)"
        fi
        [[ "$tag" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]] \
            || die "Could not determine a valid stable GitHub Release tag (got: ${tag:-<empty>})."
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
    case "$registry" in ""|dockerhub|ghcr) ;; *) die "Invalid --registry: $registry" ;; esac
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

    local docker_runtimes=""
    if has_cmd docker; then
        docker_installed=1
        if docker_runtimes="$(docker info --format '{{json .Runtimes}}' 2>/dev/null)"; then
            has_docker=1
            docker compose version >/dev/null 2>&1 && has_compose=1
        fi
    fi
    if [[ "$has_docker" == 1 ]] && has_cmd nvidia-smi && nvidia-smi >/dev/null 2>&1; then
        [[ "$docker_runtimes" == *'"nvidia"'* ]] && has_gpu=1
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

    # Track whether the user supplied flags up front (so Back only revisits interactive steps).
    local fixed_mode="$mode" fixed_surface="$surface" fixed_registry="$registry"
    local fixed_runtime="$runtime" fixed_gpu="$gpu"

    if can_prompt; then
        local step=0 rc=0
        local def_rt="none"
        [[ "$has_host_ollama" == 1 || "$has_host_llamacpp" == 1 ]] && def_rt="host"

        # Helper to format human-facing surface label ("gui" for internal "web").
        fmt_surface() {
            [[ "$1" == "web" ]] && printf 'gui' || printf '%s' "$1"
        }

        # Build live breadcrumb for the current step.
        set_breadcrumb() {
            local up_to="$1"
            local parts=()
            [[ "$up_to" -ge 1 && -n "$mode" ]] && parts+=("$mode")
            [[ "$up_to" -ge 2 && -n "$surface" ]] && parts+=("$(fmt_surface "$surface")")
            if [[ "$up_to" -ge 3 ]]; then
                if [[ "$mode" == "prebuilt" && -n "$registry" ]]; then
                    parts+=("$registry")
                elif [[ "$mode" != "prebuilt" && -n "$install_dir" ]]; then
                    parts+=("$install_dir")
                fi
            fi
            if [[ "$up_to" -ge 4 && "$mode" == "compose" && -n "$runtime" ]]; then
                parts+=("$runtime")
            fi
            if [[ "$up_to" -ge 5 && "$mode" == "compose" && ( "$runtime" == "ollama" || "$runtime" == "llamacpp" ) ]]; then
                [[ "$gpu" == "1" ]] && parts+=("gpu") || parts+=("cpu")
            fi
            if [[ ${#parts[@]} -eq 0 ]]; then
                BREADCRUMB=""
            else
                local joined="${parts[0]}" j
                for (( j = 1; j < ${#parts[@]}; j++ )); do
                    joined="${joined} · ${parts[$j]}"
                done
                BREADCRUMB="Selected: ${joined}"
            fi
        }

        while true; do
            case "$step" in
                0)
                    if [[ -n "$fixed_mode" ]]; then
                        mode="$fixed_mode"; step=1; continue
                    fi
                    set_breadcrumb 0
                    local mode_keys=("$recommended_mode")
                    local m
                    for m in prebuilt compose local; do
                        [[ "$m" != "$recommended_mode" ]] && mode_keys+=("$m")
                    done
                    local mode_labels=() m_sel=0 i_m
                    for (( i_m = 0; i_m < ${#mode_keys[@]}; i_m++ )); do
                        local mk="${mode_keys[$i_m]}" tag=""
                        [[ "$i_m" == 0 ]] && tag=" (recommended)"
                        [[ "$mode" == "$mk" ]] && m_sel="$i_m"
                        case "$mk" in
                            prebuilt) mode_labels+=("prebuilt — Run ready multi-arch Docker image${tag}") ;;
                            compose)  mode_labels+=("compose  — Clone repo and run via Docker Compose${tag}") ;;
                            local)    mode_labels+=("local    — Clone repo and run locally with uv${tag}") ;;
                        esac
                    done
                    rc=0
                    menu_select "Installation mode:" "$m_sel" 0 "${mode_labels[@]}" || rc=$?
                    mode="${mode_keys[$MENU_RESULT]}"
                    step=1
                    ;;
                1)
                    if [[ -n "$fixed_surface" ]]; then
                        surface="$fixed_surface"; step=2; continue
                    fi
                    set_breadcrumb 1
                    local s_def=0
                    [[ "$surface" == "cli" ]] && s_def=1
                    rc=0
                    menu_select "Interface:" "$s_def" 1                         "gui — Browser UI on http://127.0.0.1:2866 (recommended)"                         "cli — Headless CLI runner" || rc=$?
                    if [[ "$rc" == 2 ]]; then step=0; continue; fi
                    case "$MENU_RESULT" in
                        0) surface="web" ;;
                        1) surface="cli" ;;
                    esac
                    step=2
                    ;;
                2)
                    if [[ "$mode" == "prebuilt" ]]; then
                        if [[ -n "$fixed_registry" ]]; then
                            registry="$fixed_registry"; step=5; continue
                        fi
                        set_breadcrumb 2
                        local r_def=0
                        [[ "$registry" == "ghcr" ]] && r_def=1
                        rc=0
                        menu_select "Container registry:" "$r_def" 1                             "dockerhub — ${dockerhub_image} (recommended)"                             "ghcr      — ${ghcr_image}" || rc=$?
                        if [[ "$rc" == 2 ]]; then step=1; continue; fi
                        case "$MENU_RESULT" in
                            0) registry="dockerhub" ;;
                            1) registry="ghcr" ;;
                        esac
                        step=5
                    else
                        set_breadcrumb 2
                        rc=0
                        prompt_line_nav "Install directory" "$install_dir" || rc=$?
                        if [[ "$rc" == 2 ]]; then step=1; continue; fi
                        install_dir="$PROMPT_RESULT"
                        if [[ "$mode" == "compose" ]]; then step=3; else step=5; fi
                    fi
                    ;;
                3)
                    if [[ -n "$fixed_runtime" ]]; then
                        runtime="$fixed_runtime"; step=4; continue
                    fi
                    set_breadcrumb 3
                    local rt_keys=("$def_rt") r_k
                    for r_k in host ollama llamacpp none; do
                        [[ "$r_k" != "$def_rt" ]] && rt_keys+=("$r_k")
                    done
                    local rt_labels=() rt_sel=0 i_r
                    for (( i_r = 0; i_r < ${#rt_keys[@]}; i_r++ )); do
                        local rk="${rt_keys[$i_r]}" tag=""
                        [[ "$i_r" == 0 ]] && tag=" (recommended)"
                        [[ "$runtime" == "$rk" ]] && rt_sel="$i_r"
                        case "$rk" in
                            host)     rt_labels+=("host     — Use Ollama or llama.cpp running on host${tag}") ;;
                            ollama)   rt_labels+=("ollama   — Start bundled Ollama container${tag}") ;;
                            llamacpp) rt_labels+=("llamacpp — Start bundled llama.cpp container${tag}") ;;
                            none)     rt_labels+=("none     — Configure providers later in Settings${tag}") ;;
                        esac
                    done
                    rc=0
                    menu_select "LLM runtime:" "$rt_sel" 1 "${rt_labels[@]}" || rc=$?
                    if [[ "$rc" == 2 ]]; then step=2; continue; fi
                    runtime="${rt_keys[$MENU_RESULT]}"
                    step=4
                    ;;
                4)
                    if [[ "$runtime" == "ollama" || "$runtime" == "llamacpp" ]]; then
                        if [[ -z "$fixed_gpu" ]]; then
                            set_breadcrumb 4
                            local gpu_keys=("0" "1") gpu_labels=() g_sel=0
                            if [[ "$has_gpu" == 1 ]]; then
                                gpu_keys=("1" "0")
                                gpu_labels=(
                                    "yes — Use NVIDIA GPU via Container Toolkit (recommended)"
                                    "no  — CPU only"
                                )
                                [[ "$gpu" == "0" ]] && g_sel=1
                            else
                                gpu_labels=(
                                    "no  — CPU only (recommended)"
                                    "yes — Use NVIDIA GPU via Container Toolkit"
                                )
                                [[ "$gpu" == "1" ]] && g_sel=1
                            fi
                            rc=0
                            menu_select "Enable NVIDIA GPU?" "$g_sel" 1 "${gpu_labels[@]}" || rc=$?
                            if [[ "$rc" == 2 ]]; then step=3; continue; fi
                            gpu="${gpu_keys[$MENU_RESULT]}"
                        fi
                        if [[ "$runtime" == "llamacpp" && -z "$models_dir" ]]; then
                            set_breadcrumb 5
                            rc=0
                            prompt_line_nav "Path to GGUF models directory" "" || rc=$?
                            if [[ "$rc" == 2 ]]; then step=3; continue; fi
                            models_dir="$PROMPT_RESULT"
                            [[ -n "$models_dir" ]] || die "--models-dir is required for llama.cpp"
                        fi
                        if [[ "$runtime" == "ollama" && -z "$pull_model" ]]; then
                            set_breadcrumb 5
                            rc=0
                            prompt_line_nav "Ollama model to pull now (blank to skip)" "" || rc=$?
                            if [[ "$rc" == 2 ]]; then step=3; continue; fi
                            pull_model="$PROMPT_RESULT"
                        fi
                    fi
                    step=5
                    ;;
                5)
                    set_breadcrumb 5
                    rc=0
                    menu_select "Ready to install?" 0 1                         "Start installation"                         "Go back and change options" || rc=$?
                    if [[ "$rc" == 2 || "$MENU_RESULT" == 1 ]]; then
                        if [[ "$mode" == "compose" ]]; then step=3
                        elif [[ "$mode" == "prebuilt" ]]; then step=2
                        else step=1; fi
                        continue
                    fi
                    break
                    ;;
            esac
        done
    else
        mode="${mode:-$recommended_mode}"
        surface="${surface:-web}"
        registry="${registry:-dockerhub}"
        if [[ "$mode" == "compose" && -z "$runtime" ]]; then
            [[ "$has_host_ollama" == 1 || "$has_host_llamacpp" == 1 ]] && runtime="host" || runtime="none"
        fi
        runtime="${runtime:-none}"
        if [[ "$mode" == "compose" && ( "$runtime" == "ollama" || "$runtime" == "llamacpp" ) ]]; then
            gpu="${gpu:-$has_gpu}"
            if [[ "$runtime" == "llamacpp" && -z "$models_dir" ]]; then
                die "--models-dir is required for llama.cpp"
            fi
        fi
    fi

    registry="${registry:-dockerhub}"
    local image="$dockerhub_image"
    [[ "$registry" == "ghcr" ]] && image="$ghcr_image"
    [[ "$mode" != "prebuilt" ]] && install_dir="$(expand_path "$install_dir")"
    [[ -n "$models_dir" ]] && models_dir="$(expand_path "$models_dir")"

    sync_repo_tag() {
        local tag="$1"
        if [[ -d "${install_dir}/.git" ]]; then
            if [[ "$dry_run" != 1 && -n "$(git -C "$install_dir" status --porcelain --untracked-files=no)" ]]; then
                die "${install_dir} has local changes; commit/stash them or choose another --dir."
            fi
            log "Checking out ${tag} in ${install_dir}"
            if ! git -C "$install_dir" rev-parse -q --verify "refs/tags/${tag}" >/dev/null 2>&1; then
                run_cmd git -C "$install_dir" fetch --depth 1 origin "refs/tags/${tag}:refs/tags/${tag}"
            fi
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
        curl_secure "$archive_url" -o "${tmpdir}/assets.tar.gz" \
            || die "Failed to download ${archive_url}."
        curl_secure "$sum_url" -o "${tmpdir}/assets.tar.gz.sha256" \
            || die "Missing checksum file ${sum_url}; aborting."

        expected="$(awk 'NR==1{print tolower($1)}' "${tmpdir}/assets.tar.gz.sha256")"
        [[ "$expected" =~ ^[0-9a-f]{64}$ ]] || die "Invalid SHA-256 checksum format in ${sum_url}."
        if has_cmd sha256sum; then
            actual="$(sha256sum "${tmpdir}/assets.tar.gz" | awk 'NR==1{print tolower($1)}')"
        else
            actual="$(shasum -a 256 "${tmpdir}/assets.tar.gz" | awk 'NR==1{print tolower($1)}')"
        fi
        [[ "$expected" == "$actual" ]] || die "SHA-256 mismatch for lmao-assets-${tag}.tar.gz"
        log "SHA-256 verified."

        stage_static="${tmpdir}/static"
        mkdir -p "$stage_static"
        tar -xzf "${tmpdir}/assets.tar.gz" --no-same-owner --no-same-permissions -C "$stage_static"
        mkdir -p "${install_dir}/static"
        # Replace generated subdirs cleanly without leaving stale files from older releases.
        local sub copied=0
        for sub in css js vendor fonts; do
            if [[ -d "${stage_static}/${sub}" ]]; then
                rm -rf -- "${install_dir}/static/${sub}"
                mv -- "${stage_static}/${sub}" "${install_dir}/static/${sub}"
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
                else
                    local owner=""
                    if owner="$(docker container inspect -f '{{ index .Config.Labels "io.github.kvitkx.lmao.installer" }}' lmao 2>/dev/null)"; then
                        [[ -n "$owner" ]] || die "A container named 'lmao' exists but was not created by this installer; remove it manually."
                        log "Replacing existing 'lmao' container (data volume lmao_data is preserved)"
                        run_cmd docker rm -f lmao
                    fi
                fi
                log "Starting lmao web UI on http://127.0.0.1:2866"
                run_cmd docker run -d --name lmao --label io.github.kvitkx.lmao.installer=1 --restart unless-stopped \
                    --cap-drop=ALL --security-opt no-new-privileges --pids-limit 128 \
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

            local compose_rt="${runtime:-none}"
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
                local escaped_make_args="" ma
                for ma in "${make_args[@]}"; do
                    escaped_make_args+=" $(printf '%q' "$ma")"
                done
                printf '  make -C %q up-cli%s ARGS="validate project.jsonl"\n' "$install_dir" "$escaped_make_args"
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
