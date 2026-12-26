#!/usr/bin/env bash
# Compares a release with the one production runs, before anything changes (ADR-036, docs/11g
# RB-25). Deploy production and Production setup run it after approval.
#
#   production-compare.sh promote <production's commit> <release commit>
#   production-compare.sh setup <production's commit> <release commit>
#   production-compare.sh rollback <production's commit> <target commit>
#
# Every mode: both are 40-hex commits on main (ancestors of origin/main).
# promote, setup: the release is production's commit or newer (a descendant of it): an older
#   one is a rollback (Deploy production, action=rollback, which checks migrations). The
#   release still has every migration production has run (none deleted).
# promote: the published customer templates do not change; Production setup (release=staging)
#   uploads them before it deploys.
# rollback: both releases have the same migrations; the older code may not run on the newer
#   schema, so roll forward instead (RB-08). The bucket keeps the newer templates (a warning).
set -euo pipefail
mode="${1:-}"
live="${2:-}"
release="${3:-}"
migrations=apps/api/migrations/versions
templates=infra/cloudformation/published

case "$mode" in
  promote | setup | rollback) ;;
  *)
    echo "usage: production-compare.sh promote|setup|rollback <production's commit> <release commit>"
    exit 2
    ;;
esac
for commit in "$live" "$release"; do
  if ! [[ "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "refusing: '$commit' is not a 40-character commit."
    exit 1
  fi
  if ! git merge-base --is-ancestor "$commit" origin/main; then
    echo "refusing: $commit is not on main."
    exit 1
  fi
done

if [ "$mode" = rollback ]; then
  if ! git diff --quiet "$release" "$live" -- "$migrations"; then
    echo "refusing: $live and $release differ in database migrations: the older code may not run"
    echo "on the newer schema. Roll forward with a fix instead (RB-08, RB-25)."
    exit 1
  fi
  if ! git diff --quiet "$release" "$live" -- "$templates"; then
    echo "::warning::The customer templates differ between the two releases; the bucket keeps the newer ones (RB-25)."
  fi
  echo "production runs $live; rolling back to $release"
  exit 0
fi

if ! git merge-base --is-ancestor "$live" "$release"; then
  echo "refusing: $release is not newer than production's $live: use Deploy production with"
  echo "action=rollback, which checks the migrations first."
  exit 1
fi
lacking=$(git diff --name-only --no-renames --diff-filter=D "$live" "$release" -- "$migrations")
if [ -n "$lacking" ]; then
  echo "refusing: $release lacks database migrations production has run:"
  echo "$lacking"
  exit 1
fi
if [ "$mode" = promote ] && ! git diff --quiet "$live" "$release" -- "$templates"; then
  echo "refusing: the release changes the published customer templates. Run Production setup"
  echo "with release=staging, which uploads them before it deploys (RB-25)."
  exit 1
fi
echo "production runs $live; $mode $release"
