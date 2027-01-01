# Maintenance

Runbook for automated dependency updates, alerts, releases, and repository settings outside git.

## Dependency updates

Dependabot (`.github/dependabot.yml`) opens two grouped pull requests:

| Group | Schedule | Covers |
|---|---|---|
| `runtime` | Weekly, Monday 03:00 UTC | `uv`, `Dockerfile`, Compose, `npm` |
| `ci-tooling` | Monthly | GitHub Actions, `docker/tools.Dockerfile` |

Version updates wait out a 7-day cooldown. Security updates, the `python` base image, and the Playwright pair skip the cooldown.

`dependabot-automerge.yml` enables squash auto-merge for:

- patch and minor updates (including `0.x` minors and digest-only Docker bumps);
- any pull request labelled `security`.

Major updates without `security` get a comment and require manual merge. Auto-merge still requires all `Protect main` CI checks.

## Alerts

A failed run of `security.yml` (daily, 01:34 UTC), `release.yml`, or `auto-bump.yml` on `main` opens or updates one `maintenance` issue. The next green run closes it.

| Failed job | Action |
|---|---|
| `audit`, `audit-npm` | Merge the Dependabot security PR, then release. |
| `scan-published` (*to fix*) | Merge the `runtime` PR that bumps the base digest, then release. |
| `scan-published` (*pending*) | Base OS fix is already on `main`; cut a release to update the published image. |
| `scan-published` (*waiting*) | Wait for an upstream base image rebuild. Fails only after `BASE_MAX_AGE_DAYS` (30). |
| `zizmor` | Fix the workflow using the Code scanning alert. |
| `ci` (release) | Fix the broken `main` branch. |
| `build-test` (release) | Check why the platform build or verification failed. |
| `publish` (release) | Check why the multi-arch index failed to assemble or push. |
| `github-release` (release) | Tagging failed after push; check release logs. |
| `bump` (auto-bump) | Check `MAINTENANCE_APP_CLIENT_ID` and `MAINTENANCE_APP_PRIVATE_KEY` in Actions and Dependabot secrets and verify the App installation. Test with `dry-run`. |

For forks, run `make PUBLISHED_IMAGE=<image> scan-published`.

## Releases

A push to `main` that changes `pyproject.toml` checks for an untagged version. You can also run the workflow manually from `main` (`workflow_dispatch`) to retry a failed release. The workflow builds and verifies the image only when it publishes a release. Each platform (`linux/amd64` and `linux/arm64`) builds and tests on its own runner. Dependabot merges do not publish.

`auto-bump.yml` runs Mondays at 05:46 UTC and opens a patch release PR (`make bump PART=patch`) when every commit since the newest tag is `fix`, `ci`, `docs`, `chore(deps)`, or `chore(ci)`. Any `feat`, `!`, `refactor`, `test`, `perf`, or other `chore` requires a manual release.

The workflow skips without error if the last release run is red, a bump PR is open, or nothing is unreleased. An open `Security workflow failed` issue does not block it. Test it without opening a PR via `workflow_dispatch` with `dry-run`.

### Promoting `rc` to stable

1. Set `version` in `pyproject.toml` to `X.Y.ZrcN` and merge. Publishes prerelease `vX.Y.Z-rc.N` (`latest`, `X`, and `X.Y` do not move).
2. Test `vX.Y.Z-rc.N` and verify its signature ([SECURITY](../SECURITY.md)).
3. Set `version` to `X.Y.Z` and merge with no other commits in between. Stable is rebuilt from `main` with a new digest and signature.

## Settings outside git

| Setting | Value |
|---|---|
| Ruleset `Protect main` | Squash only, linear history, dismiss stale reviews, resolve threads, 0 approvals; required checks: `Check workflows`, `Check code`, `Check image` |
| Ruleset `Protect v* tags` | Block deletion, update, and force push |
| Repository | `allow_auto_merge=true`, `delete_branch_on_merge=true` |
| Secrets `MAINTENANCE_APP_CLIENT_ID`, `MAINTENANCE_APP_PRIVATE_KEY` | GitHub App (`Contents` and `Pull requests` read/write), installed on `kvitkx/lmao` |
| Secrets `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` | Docker Hub push credentials |
| Variable `DOCKERHUB_REPOSITORY` | `namespace/name` of the Docker Hub image |
| Package `ghcr.io/kvitkx/lmao/signatures` | Public visibility, so `cosign verify` works without auth |
| Label `maintenance` | Created by the alert script if missing |

- Store `MAINTENANCE_APP_CLIENT_ID` and `MAINTENANCE_APP_PRIVATE_KEY` in both **Actions secrets** (`auto-bump.yml`) and **Dependabot secrets** (`dependabot-automerge.yml`). Without them, PRs created by `GITHUB_TOKEN` will not trigger required workflows.
- GitHub disables scheduled workflows after 60 days without repository activity (Dependabot merges do not count). Re-enable them in the **Actions** tab.