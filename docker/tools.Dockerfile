# NOT BUILT. Version registry for CI tool images (read by ci.mk, tracked by Dependabot).
# Format is strict: one `FROM <image> AS <name>` per line; <name> is what ci.mk looks up.
# Pin every image by digest: FROM image:tag@sha256:<index digest> AS name
FROM rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 AS actionlint
FROM ghcr.io/zizmorcore/zizmor:1.33.1@sha256:ecd3ffe6158de1322e05a044ed43749bee12b1dccb7e1a7859bc6ac4b2a1c516 AS zizmor
FROM hadolint/hadolint:v2.16.1-alpine@sha256:852e4609764fec1b365d00938c39b88e985ed0cee41232a0a7650806f785965c AS hadolint
FROM koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149 AS shellcheck
FROM aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36 AS trivy
FROM registry:3.1.3@sha256:29172d09b5bc18e830ee72cb587f969766f6305b479daacab52575e1bbc27469 AS registry