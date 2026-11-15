#!/bin/sh
# Per-user install: no root, no changes to saved credentials or settings.
set -eu
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
case "$(uname -s)" in
  Linux)
    destination="${XDG_DATA_HOME:-$HOME/.local/share}/ragbits-desktop"
    mkdir -p "$destination" "${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    install -m 755 "$source_dir/ragbits-desktop" "$destination/ragbits-desktop.new"
    mv -f "$destination/ragbits-desktop.new" "$destination/ragbits-desktop"
    cp "$source_dir/ragbits-desktop.toml" "$destination/ragbits-desktop.toml"
    chmod 755 "$destination/ragbits-desktop"
    # Quote Desktop Entry Exec separately from shell quoting.
    # sed escapes literal Desktop Entry metacharacters
    # shellcheck disable=SC2016
    exec_path=$(printf '%s' "$destination/ragbits-desktop" | sed 's/\\/\\\\/g; s/"/\\"/g; s/`/\\`/g; s/\$/\\$/g; s/%/%%/g')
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
    cp "$source_dir/ragbits-desktop.toml" "$destination/ragbits-desktop.toml"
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
printf 'Installed in %s\nOpen Ragbits Desktop from your applications menu to sign in.\n' "$destination"
