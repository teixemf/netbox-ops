#!/usr/bin/env bash
# Keep test identifiers visible in check annotations when logs are unavailable.
# Do not publish exception messages or other application output in annotations.
set -euo pipefail
awk '{ print; if (/^(FAIL|ERROR): [a-zA-Z0-9_]+ [(][a-zA-Z0-9_.]+[)]$/) print "::error::" $0; fflush() }'
