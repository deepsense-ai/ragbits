#!/bin/sh
# ragbits v2 installer: puts the `ragbits` CLI on your PATH and the chat UI beside it.
#
#   curl -LsSf @DIST_URL@/install.sh | sh
#
# Then `ragbits init` creates a sample project, and `ragbits skills` adds the coding-agent skills to
# one you already have. Everything comes from the site this script was served from (ADR 0277):
# bin/serve_website.py writes its own origin into this file when it serves it.
#
# Settings (environment):
#   RAGBITS_DIST_URL      the site to install from         (default: the one that served this)
#   RAGBITS_INSTALL_DIR   where the `ragbits` binary goes     (default: ~/.local/bin)
#   XDG_DATA_HOME       the chat UI goes to $XDG_DATA_HOME/ragbits/chat (default: ~/.local/share)
#   RAGBITS_NO_UV=1       do not install uv when it is missing
set -eu

DIST_URL="${RAGBITS_DIST_URL:-@DIST_URL@}"
DIST_URL="${DIST_URL%/}"
BIN_DIR="${RAGBITS_INSTALL_DIR:-$HOME/.local/bin}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ragbits"

say() { printf '  %s\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die() { printf '  \033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

need() { command -v "$1" >/dev/null 2>&1 || die "this installer needs \`$1\`"; }
need curl
need tar
need uname

# The same scheme the script itself came over: an https site never falls back to http. The website
# is served over plain http on localhost and private networks for now (bin/serve_website.py).
case "$DIST_URL" in
  https://*) PROTO='=https' ;;
  http://*) PROTO='=http,https' ;;
  *) die "RAGBITS_DIST_URL must be an http(s) URL, not $DIST_URL" ;;
esac
fetch() { curl --proto "$PROTO" --tlsv1.2 -fsSL "$1" -o "$2" || die "could not download $1"; }

platform() {
  os=$(uname -s)
  arch=$(uname -m)
  case "$os" in
    Linux) os=linux ;;
    Darwin) os=macos ;;
    *) die "unsupported operating system: $os (Linux and macOS are supported; on Windows use WSL)" ;;
  esac
  case "$arch" in
    x86_64 | amd64) arch=x86_64 ;;
    arm64 | aarch64) arch=aarch64 ;;
    *) die "unsupported architecture: $arch" ;;
  esac
  echo "$os-$arch"
}

PLATFORM=$(platform)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT INT TERM

say "installing the ragbits CLI ($PLATFORM) from $DIST_URL"
fetch "$DIST_URL/cli/ragbits-$PLATFORM" "$TMP/ragbits"
chmod +x "$TMP/ragbits"
mkdir -p "$BIN_DIR"
mv "$TMP/ragbits" "$BIN_DIR/ragbits"
ok "ragbits → $BIN_DIR/ragbits"

say "installing the chat UI"
fetch "$DIST_URL/chat/chat.tar.gz" "$TMP/chat.tar.gz"
rm -rf "$DATA_DIR/chat.new"
mkdir -p "$DATA_DIR/chat.new"
tar -xzf "$TMP/chat.tar.gz" -C "$DATA_DIR/chat.new"
rm -rf "$DATA_DIR/chat"
mv "$DATA_DIR/chat.new" "$DATA_DIR/chat"
ok "chat UI → $DATA_DIR/chat"

# `ragbits init` resolves a new project's packages from this same site's wheel index.
printf '%s\n' "$DIST_URL" > "$DATA_DIR/dist-url"

# uv resolves every project's packages; `ragbits init` runs it.
if command -v uv >/dev/null 2>&1; then
  ok "uv $(uv --version 2>/dev/null | cut -d' ' -f2) already installed"
elif [ "${RAGBITS_NO_UV:-}" = "1" ]; then
  say "uv is missing and RAGBITS_NO_UV=1 — install it before \`ragbits init\`: https://docs.astral.sh/uv/"
else
  say "installing uv (the Python package manager projects use)"
  curl --proto '=https' --tlsv1.2 -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  ok "uv installed"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) on_path=1 ;;
  *) on_path=0 ;;
esac

echo
ok "done"
if [ "$on_path" = 0 ]; then
  say "add $BIN_DIR to your PATH first:  export PATH=\"$BIN_DIR:\$PATH\""
fi
say "create a sample project:           ragbits init"
say "add skills to an existing project: cd your-project && ragbits skills"
