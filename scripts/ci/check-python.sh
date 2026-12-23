#!/usr/bin/env bash
# Check that the Dockerfile Python major.minor satisfies requires-python in pyproject.toml.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

docker_mm="$(sed -nE 's/^FROM[[:space:]]+python:([0-9]+\.[0-9]+)[.-].*/\1/p' Dockerfile | head -n1)"
[[ -n "$docker_mm" ]] || die "Cannot parse Python version from the Dockerfile FROM line."

have="$(sed -nE 's/^requires-python[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' pyproject.toml)"
[[ -n "$have" ]] || die "Cannot find requires-python in pyproject.toml."

python3 - "$docker_mm" "$have" << 'PY' || die "requires-python is \"$have\", which does not allow Dockerfile Python $docker_mm."
import sys

def parse_mm(text: str) -> tuple[int, int]:
    parts = text.strip().split(".")
    return (int(parts[0]), int(parts[1]))

docker_v = parse_mm(sys.argv[1])
spec = sys.argv[2]

for raw in spec.split(","):
    clause = raw.strip()
    if not clause:
        continue
    if clause.startswith(">="):
        if docker_v < parse_mm(clause[2:]):
            sys.exit(1)
    elif clause.startswith(">"):
        if docker_v <= parse_mm(clause[1:]):
            sys.exit(1)
    elif clause.startswith("<="):
        if docker_v > parse_mm(clause[2:]):
            sys.exit(1)
    elif clause.startswith("<"):
        if docker_v >= parse_mm(clause[1:]):
            sys.exit(1)
    elif clause.startswith("=="):
        if docker_v != parse_mm(clause[2:].removesuffix(".*")):
            sys.exit(1)
    else:
        sys.exit(1)
PY

log "Python $docker_mm satisfies requires-python ($have)."
