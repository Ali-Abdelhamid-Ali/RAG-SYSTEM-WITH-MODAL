#!/usr/bin/env bash
# Local host operations only; never starts Tailscale or changes firewall rules.
set -Eeuo pipefail
umask 077
exec "${PYTHON:-python3}" "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/observability_runtime.py" "$@"
