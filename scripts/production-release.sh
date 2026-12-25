#!/usr/bin/env bash
# Works out the release Deploy production promotes (ADR-036, docs/11g RB-25): the commit staging
# runs now, and the signed image digest built from it. Refuses unless
#   1. staging's /api/healthz reports the commit its image was built from (the build stamp);
#   2. that commit is the one asked for (EXPECTED_COMMIT, when given): staging may have moved
#      on since the approver read the plan;
#   3. the commit is on main (an ancestor of origin/main; needs a checkout with full history);
#   4. cosign verifies the image tagged sha-<commit> as signed by container.yml on main of this
#      repository, through GitHub's OIDC issuer; the digest comes from that verification.
# Writes RELEASE_COMMIT and RELEASE_DIGEST to $GITHUB_OUTPUT (or prints them).
#
# Env: STAGING_URL (https://host), IMAGE (ghcr.io/<owner>/cloudoptics-api), IDENTITY (the signing
# workflow's identity), EXPECTED_COMMIT (optional, 40 hex).
set -euo pipefail
: "${STAGING_URL:?}" "${IMAGE:?}" "${IDENTITY:?}"
issuer=https://token.actions.githubusercontent.com
expected="${EXPECTED_COMMIT:-}"

build=$(curl -sSf --max-time 20 "$STAGING_URL/api/healthz" | jq -r '.build // empty')
if ! [[ "$build" =~ ^[0-9a-f]{40}$ ]]; then
  echo "refusing: staging's /api/healthz reports no build commit (its image predates the build"
  echo "stamp, ADR-036). Let Deploy staging run once from main, then try again."
  exit 1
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
digest=$(cosign verify "$IMAGE:sha-$build" --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$issuer" | jq -r '.[0].critical.image."docker-manifest-digest"')
if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "refusing: no verified digest for $IMAGE:sha-$build."
  exit 1
fi
echo "release: commit $build, image $digest (signed by container.yml on main)"
out="${GITHUB_OUTPUT:-/dev/stdout}"
{
  echo "commit=$build"
  echo "digest=$digest"
} >> "$out"
