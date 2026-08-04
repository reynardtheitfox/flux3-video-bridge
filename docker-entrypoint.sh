#!/bin/sh
set -eu

install -d -m 0700 -o hermes -g hermes /config/hermes /config/bridge
exec /command/s6-setuidgid hermes "$@"
