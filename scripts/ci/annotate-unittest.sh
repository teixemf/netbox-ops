#!/usr/bin/env bash
# Keep test identifiers visible in check annotations when logs are unavailable.
# Do not publish exception messages or other application output in annotations.
set -euo pipefail
awk '{
  print
  if (match($0, /^(FAIL|ERROR): [a-zA-Z0-9_]+ [(][a-zA-Z0-9_.]+[)]/)) {
    identifier = substr($0, 1, RLENGTH)
    if (!seen[identifier]++) print "::error::" identifier
  }
  fflush()
}'
