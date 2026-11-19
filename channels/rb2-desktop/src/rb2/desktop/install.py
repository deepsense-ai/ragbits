"""Public desktop bootstrap script; saved client configuration is never overwritten."""

from __future__ import annotations

import shlex


def install_script(platform: str, download_url: str) -> str:
    expected_os = {"linux": "Linux", "macos": "Darwin"}[platform]
    return (
        _SCRIPT.replace("@OS@", shlex.quote(expected_os))
        .replace("@URL@", shlex.quote(download_url))
        .replace("@INSTALL@", _INSTALL)
    )


_SCRIPT = r"""#!/usr/bin/env bash
set -euo pipefail
main() {
    if [ "$(uname -s)" != @OS@ ]; then
        echo 'This installer is for @OS@.' >&2
        return 1
    fi
    for tool in curl unzip; do
        command -v "$tool" >/dev/null || { echo "Install $tool first." >&2; return 1; }
    done
    local bin_dir="${RAGBITS_DESKTOP_BIN_DIR:-$HOME/.local/bin}"
    local stage
    mkdir -p "$bin_dir"
    stage=$(mktemp -d "${TMPDIR:-/tmp}/ragbits-install.XXXXXXXX")
    trap 'rm -rf "$stage"' EXIT
    curl -fsSL @URL@ -o "$stage/client.zip"
    unzip -q "$stage/client.zip" -d "$stage"
    local source_dir="$stage/ragbits-desktop"
    # Validate the complete payload before replacing an existing installation.
    test -f "$source_dir/ragbits-desktop"
    test -f "$source_dir/ragbits-desktop.toml"
    local destination
@INSTALL@
    # Saved config.toml and credentials live elsewhere and are left untouched.
    ln -sfn "$destination/ragbits-desktop" "$bin_dir/ragbits-desktop"
    rm -rf "$stage"
    trap - EXIT
    printf 'Desktop client installed or updated. Quit any running client, then run:\n'
    printf '  %s/ragbits-desktop\n' "$bin_dir"
}
main
"""


_INSTALL = r"""
case "$(uname -s)" in
  Linux)
    destination="${XDG_DATA_HOME:-$HOME/.local/share}/ragbits-desktop"
    mkdir -p "$destination" "${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    install -m 755 "$source_dir/ragbits-desktop" "$destination/ragbits-desktop.new"
    mv -f "$destination/ragbits-desktop.new" "$destination/ragbits-desktop"
    if [ ! -e "$destination/ragbits-desktop.toml" ]; then
      cp "$source_dir/ragbits-desktop.toml" "$destination/ragbits-desktop.toml"
    fi
    chmod 755 "$destination/ragbits-desktop"
    # Quote Desktop Entry Exec separately from shell quoting.
    # sed escapes literal Desktop Entry metacharacters
    # shellcheck disable=SC2016
    exec_path=$(printf '%s' "$destination/ragbits-desktop" \
      | sed 's/\\/\\\\/g; s/"/\\"/g; s/`/\\`/g; s/\$/\\$/g; s/%/%%/g')
    cat > "${XDG_DATA_HOME:-$HOME/.local/share}/applications/ragbits-desktop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Ragbits Desktop
Comment=Your assistant and pet
Exec="$exec_path"
Terminal=false
Categories=Utility;
StartupWMClass=ragbits-desktop
EOF
    ;;
  Darwin)
    destination="$HOME/Applications/Ragbits Desktop.app/Contents/MacOS"
    mkdir -p "$destination"
    install -m 755 "$source_dir/ragbits-desktop" "$destination/ragbits-desktop.new"
    mv -f "$destination/ragbits-desktop.new" "$destination/ragbits-desktop"
    if [ ! -e "$destination/ragbits-desktop.toml" ]; then
      cp "$source_dir/ragbits-desktop.toml" "$destination/ragbits-desktop.toml"
    fi
    chmod 755 "$destination/ragbits-desktop"
    cat > "$destination/../Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Ragbits Desktop</string>
<key>CFBundleIdentifier</key><string>ai.ragbits.desktop</string>
<key>CFBundleExecutable</key><string>ragbits-desktop</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>NSMicrophoneUsageDescription</key><string>Talk to your assistant while holding the hotkey.</string>
<key>LSUIElement</key><true/>
</dict></plist>
EOF
    ;;
  *) echo 'Unsupported platform' >&2; exit 1 ;;
esac
"""
