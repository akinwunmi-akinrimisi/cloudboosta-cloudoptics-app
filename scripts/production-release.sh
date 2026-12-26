#!/usr/bin/env bash
# Works out, or checks again, a production release (ADR-036, docs/11g RB-25): a commit on main
# and a signed image built from it. Runs before approval (to show the release, no secrets) and
# again after it. Refuses unless
#   1. the commit is known: staging's /api/healthz reports it (the build stamp), or, when
#      STAGING_URL is empty, RELEASE_COMMIT names it;
#   2. it is the one asked for (EXPECTED_COMMIT, when given): staging may have moved on since
#      the approver read the plan;
#   3. it is on main (an ancestor of origin/main; needs a checkout with full history);
#   4. cosign verifies the image as signed by container.yml on main of this repository,
#      through GitHub's OIDC issuer, in a run that a push of exactly this commit started (the
#      certificate's workflow repository, SHA and trigger). The image is EXPECTED_DIGEST when
#      given (the digest the approver saw, or the one production runs), else the tag
#      sha-<commit>; the digest comes from the verification.
# Writes commit= and digest= to $GITHUB_OUTPUT (or prints them).
#
# Env: IMAGE (ghcr.io/<owner>/cloudoptics-api), IDENTITY (the signing workflow's identity),
# REPOSITORY (<owner>/<repo>), STAGING_URL (https://host) or RELEASE_COMMIT (40 hex), and
# optionally EXPECTED_COMMIT and EXPECTED_DIGEST.
set -euo pipefail
: "${IMAGE:?}" "${IDENTITY:?}" "${REPOSITORY:?}"
issuer=https://token.actions.githubusercontent.com
expected="${EXPECTED_COMMIT:-}"
expected_digest="${EXPECTED_DIGEST:-}"

if [ -n "${STAGING_URL:-}" ]; then
  build=$(curl -sSf --max-time 20 "$STAGING_URL/api/healthz" | jq -r '.build // empty')
  if ! [[ "$build" =~ ^[0-9a-f]{40}$ ]]; then
    echo "refusing: staging's /api/healthz reports no build commit (its image predates the build"
    echo "stamp, ADR-036). Let Deploy staging run once from main, then try again."
    exit 1
  fi
else
  build="${RELEASE_COMMIT:-}"
  if ! [[ "$build" =~ ^[0-9a-f]{40}$ ]]; then
    echo "refusing: no release commit (40 hex) was given."
    exit 1
  fi
fi
if [ -n "$expected" ] && [ "$expected" != "$build" ]; then
  echo "refusing: staging runs $build, not the requested $expected. Promote what staging runs"
  echo "(leave the commit empty), or wait for staging to run $expected."
  exit 1
fi
if ! git merge-base --is-ancestor "$build" origin/main; then
  echo "refusing: $build is not on main."
  exit 1
fi
if [ -n "$expected_digest" ]; then
  if ! [[ "$expected_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "refusing: $expected_digest is not an image digest."
    exit 1
  fi
  ref="$IMAGE@$expected_digest"
else
  ref="$IMAGE:sha-$build"
fi
digest=$(cosign verify "$ref" \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$issuer" \
  --certificate-github-workflow-repository "$REPOSITORY" \
  --certificate-github-workflow-sha "$build" \
  --certificate-github-workflow-trigger push |
  jq -r '.[0].critical.image."docker-manifest-digest"')
if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "refusing: no verified digest for $ref."
  exit 1
fi
if [ -n "$expected_digest" ] && [ "$digest" != "$expected_digest" ]; then
  echo "refusing: the registry answered $digest for $ref, not $expected_digest."
  exit 1
fi
echo "release: commit $build, image $digest (signed by container.yml on main for this commit)"
out="${GITHUB_OUTPUT:-/dev/stdout}"
{
  echo "commit=$build"
  echo "digest=$digest"
} >> "$out"
