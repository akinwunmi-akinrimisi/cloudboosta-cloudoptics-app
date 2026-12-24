#!/usr/bin/env sh
# Summarise an app log for a public CI log: exception class names, our own traceback frames
# (cloudoptics/...py", line N) and exit codes, each with a count. Never messages or app output:
# this repository is public, and so are its Actions logs (same rule as deploy-staging.yml).
# Usage: sh scripts/app-log-summary.sh FILE...
for f in "$@"; do
  [ -f "$f" ] || { echo "--- $f: no log"; continue; }
  echo "--- $f: $(wc -l < "$f") lines; exception classes, cloudoptics frames, exit codes"
  grep -oE '(^|[[:space:]])[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Exit)\b|cloudoptics/[A-Za-z0-9_/]+\.py", line [0-9]+|exit(ed)? (with )?(code|status) [0-9]+' "$f" \
    | sed 's/^[[:space:]]*//' | sort | uniq -c | sort -rn | head -40 || true
done
