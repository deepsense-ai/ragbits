#!/usr/bin/env bash
# Hash relative paths and file contents in a fixed order on macOS and Linux.
set -euo pipefail
cd "$1"
find . -type f -print0 | LC_ALL=C sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -d' ' -f1
