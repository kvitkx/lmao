#!/usr/bin/env bash
# Capture the replies of a llama.cpp router server as test fixtures.
# Starts LLAMACPP_IMAGE in router mode on a loopback port with the models of
# MODELS_DIR (any small .gguf will do), calls every endpoint the provider will
# use and saves each reply under tests/fixtures/llamacpp/ (override: OUT_DIR):
#   NAME.json | NAME.sse   the body
#   NAME.status            "<http status> <content type>"
# Identifiers and wall-clock values are pinned afterwards (created, chatcmpl
# ids, the port of the instance, the media marker, id_task and every duration or
# rate in `timings`), so a new capture differs only where the server changed.
# Token counts, cache counts and the reply text are left as they are.
# chat-cancel.sse is cut to its first whole events.
# The provider parses only fields that these files contain. Run it again and
# commit the result whenever the image changes. Review the files first: they
# hold the names of your models.
# Usage: LLAMACPP_IMAGE=ghcr.io/ggml-org/llama.cpp@sha256:... \
#        MODELS_DIR=/absolute/path make capture-llamacpp
# MODEL picks a model id (default: the first one the server lists);
# LLAMACPP_CTX sets the context size (default 2048).
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env LLAMACPP_IMAGE MODELS_DIR
command -v curl >/dev/null 2>&1 || die "curl is required."
[[ -d "$MODELS_DIR" ]] \
    || die "MODELS_DIR is not a directory: $MODELS_DIR (use an absolute path)."
[[ -n "$(find "$MODELS_DIR" -name '*.gguf' | head -n 1)" ]] \
    || die "No .gguf file in $MODELS_DIR."

host_models_dir="$(cd "$MODELS_DIR" && pwd)"
ctx="${LLAMACPP_CTX:-2048}"
out="${OUT_DIR:-tests/fixtures/llamacpp}"
# The router arguments of the Compose service: change them together.
server_args=(
    --host 0.0.0.0 --port 8080
    --models-dir /models --models-max 1 --no-models-autoload
    --parallel 1 --jinja --ctx-size "$ctx"
)

container=""

# shellcheck disable=SC2317,SC2329
remove_container() {
    [[ -n "$container" ]] || return 0
    if [[ "$1" != 0 ]]; then
        echo "=== Server log ===" >&2
        docker logs --tail 40 "$container" >&2 2>&1 || true
    fi
    docker rm -f "$container" >/dev/null 2>&1 || true
}
on_exit remove_container

log "Starting $LLAMACPP_IMAGE"
container="$(
    docker run --detach \
        --publish 127.0.0.1::8080 \
        --volume "$host_models_dir:/models:ro" \
        "$LLAMACPP_IMAGE" \
        "${server_args[@]}"
)"
base="http://$(docker port "$container" 8080/tcp | head -n 1)"

healthy=0
for _ in {1..90}; do
    [[ "$(docker inspect --format '{{.State.Running}}' "$container")" == true ]] \
        || die "The server exited."
    if curl --fail --silent --max-time 2 "$base/health" >/dev/null; then
        healthy=1
        break
    fi
    sleep 1
done
((healthy)) || die "The server did not become healthy."

# Wiped only now, so a failed run keeps the previous fixtures.
rm -rf -- "$out"
mkdir -p "$out"

# capture NAME METHOD PATH [BODY [EXT]]: saves the reply as NAME.EXT and
# "<status> <content type>" as NAME.status. A failed request is a result too.
capture() {
    local name="$1" method="$2" path="$3" body="${4:-}" ext="${5:-json}"
    local args=(--silent --show-error --max-time 120 --request "$method"
        --output "$out/$name.$ext" --write-out '%{http_code} %{content_type}')
    local meta
    if [[ -n "$body" ]]; then
        args+=(--header 'Content-Type: application/json' --data "$body")
    fi
    meta="$(curl "${args[@]}" "$base$path" || echo '000 curl-failed')"
    printf '%s\n' "$meta" > "$out/$name.status"
    log "$name: $meta"
}

# wait_state loaded|unloaded: polls /models until the router says so.
wait_state() {
    local want="$1" body
    for _ in {1..120}; do
        body="$(curl --fail --silent --max-time 10 "$base/models" || true)"
        [[ "$body" != *'"failed"'* ]] || die "The model failed to change state: $body"
        if [[ -n "$body" ]]; then
            if [[ "$want" == loaded && "$body" == *'"loaded"'* ]]; then return 0; fi
            if [[ "$want" == unloaded && "$body" != *'"loaded"'* ]]; then return 0; fi
        fi
        sleep 1
    done
    die "The model did not become $want within 120 s."
}

# chat_body PROMPT FIELDS: a chat completion body for $model.
chat_body() {
    printf '{"model":"%s","messages":[{"role":"user","content":"%s"}],%s}' \
        "$model" "$1" "$2"
}

# cache_prompt_note NAME EXT: what the reply to a request with cache_prompt
# false says about the prompt cache of the server.
cache_prompt_note() {
    local status cached
    status="$(cut -d' ' -f1 "$out/$1.status")"
    if [[ "$status" != 200 ]]; then
        warn "$1: the server answered HTTP $status to cache_prompt false."
        echo "rejected, HTTP $status"
        return 0
    fi
    cached="$(
        grep -oE '"cached_tokens" *: *[0-9]+' "$out/$1.$2" \
            | head -n 1 | grep -oE '[0-9]+$' || true
    )"
    if [[ -z "$cached" ]]; then
        echo "accepted, no cached_tokens in the reply"
    elif [[ "$cached" == 0 ]]; then
        echo "honored, cached_tokens 0"
    else
        warn "$1: cache_prompt false was ignored (cached_tokens $cached)."
        echo "ignored, cached_tokens $cached"
    fi
}

# normalize FILE: pins what changes from one capture to the next without the
# server changing. Token counts and cache counts stay: they are the evidence.
normalize() {
    awk '
        BEGIN {
            split("prompt_ms prompt_per_token_ms prompt_per_second predicted_ms predicted_per_token_ms", keys, " ")
        }
        {
            gsub(/"created":[0-9]+/, "\"created\":0")
            gsub(/chatcmpl-[A-Za-z0-9]+/, "chatcmpl-0")
            gsub(/"--port","[0-9]+"/, "\"--port\",\"0\"")
            gsub(/"media_marker":"[^"]*"/, "\"media_marker\":\"<media>\"")
            gsub(/"id_task":[0-9]+/, "\"id_task\":0")
            for (i in keys) {
                gsub("\"" keys[i] "\":[0-9.eE+-]+", "\"" keys[i] "\":0")
            }
            if (match($0, /"predicted_n":[0-9]+/)) {
                count = substr($0, RSTART, RLENGTH)
                sub(/.*:/, "", count)
                # A reply of one token has no decode rate: the server says 0.
                rate = (count + 0 >= 2) ? "1.0" : "0.0"
                gsub(/"predicted_per_second":[0-9.eE+-]+/, "\"predicted_per_second\":" rate)
            }
            print
        }
    ' "$1" > "$1.tmp"
    mv "$1.tmp" "$1"
}

capture health GET /health
capture models-initial GET /models
capture v1-models-initial GET /v1/models
capture props-router GET /props

model="${MODEL:-}"
if [[ -z "$model" ]]; then
    model="$(
        grep -oE '"id" *: *"[^"]+"' "$out/models-initial.json" \
            | head -n 1 | sed -E 's/.*: *"([^"]+)"/\1/' || true
    )"
fi
[[ -n "$model" ]] || die "No model id in models-initial.json: set MODEL."
log "Model: $model"

prompt='Reply with the single word: ok.'
sampling='"temperature":0,"seed":1'
schema='"response_format":{"type":"json_schema","json_schema":{"name":"response","strict":true,"schema":{"type":"object","properties":{"score":{"type":"integer"}},"required":["score"],"additionalProperties":false}}}'

capture models-load-missing POST /models/load '{"model":"does-not-exist"}'
capture chat-not-loaded POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16")"

capture models-load POST /models/load "{\"model\":\"$model\"}"
capture models-after-load-request GET /models
wait_state loaded
capture models-loaded GET /models
capture props-model GET "/props?model=$model"
capture v1-models-loaded GET /v1/models

capture chat-completion POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16")"
capture chat-stream POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16,\"stream\":true,\"stream_options\":{\"include_usage\":true}")" sse
capture chat-stream-length POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":1,\"stream\":true,\"stream_options\":{\"include_usage\":true}")" sse
# The same prompt again with the prompt cache off. The server keeps the cache on
# by default and the previous requests have filled it, so a reply that still
# reports cached tokens ignored the field.
no_cache='"cache_prompt":false'
capture chat-no-cache POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16,$no_cache")"
capture chat-stream-no-cache POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16,\"stream\":true,\"stream_options\":{\"include_usage\":true},$no_cache")" sse
cache_note="$(cache_prompt_note chat-no-cache json); stream: $(cache_prompt_note chat-stream-no-cache sse)"
log "cache_prompt false: $cache_note"

capture chat-json-schema POST /v1/chat/completions \
    "$(chat_body 'Give a score from 0 to 100 as JSON.' "$sampling,\"max_tokens\":32,$schema")"
capture chat-unknown-model POST /v1/chat/completions \
    "{\"model\":\"does-not-exist\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":4}"

# A prompt of about three times the context window.
words=$((ctx * 3))
long="$(awk -v n="$words" 'BEGIN { for (i = 0; i < n; i++) printf "word " }')"
capture chat-overflow POST /v1/chat/completions \
    "$(chat_body "$long" "$sampling,\"max_tokens\":16")"

log "Dropping a stream after 3 s"
curl --silent --no-buffer --max-time 3 --request POST \
    --header 'Content-Type: application/json' \
    --data "$(chat_body 'Count from 1 to 500, one number per line.' "$sampling,\"max_tokens\":512,\"stream\":true")" \
    --output "$out/chat-cancel.sse" \
    "$base/v1/chat/completions" || true
sleep 3
capture slots-after-cancel GET "/slots?model=$model"

capture models-unload POST /models/unload "{\"model\":\"$model\"}"
wait_state unloaded
capture models-unloaded GET /models
capture chat-after-unload POST /v1/chat/completions \
    "$(chat_body "$prompt" "$sampling,\"max_tokens\":16")"

# Whole events only: the dropped stream shows that it ends without [DONE] and
# without a finish reason, and nothing else.
head -n 12 "$out/chat-cancel.sse" > "$out/chat-cancel.sse.tmp"
mv "$out/chat-cancel.sse.tmp" "$out/chat-cancel.sse"

for file in "$out"/*.json "$out"/*.sse; do
    normalize "$file"
done

{
    printf 'image: %s\n' "$LLAMACPP_IMAGE"
    printf 'image id: %s\n' "$(docker image inspect --format '{{.Id}}' "$LLAMACPP_IMAGE")"
    printf 'model: %s\n' "$model"
    printf 'args: %s\n' "${server_args[*]}"
    printf 'cache_prompt false: %s\n' "$cache_note"
    printf 'captured: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$out/MANIFEST.txt"

log "Fixtures written to $out. Review them, then commit."
