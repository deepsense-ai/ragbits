#!/usr/bin/env bash
# Install the packed libraries and extension UIs outside the workspace. Check the
# public exports in TypeScript and Node without any workspace aliases or links.
# Run npm run build:lib first.
set -euo pipefail

# With an output directory, keep the exact tarballs that passed the smoke test.
output=${1:-}
if [[ -n "$output" ]]; then
    mkdir -p "$output"
    output=$(cd "$output" && pwd)
fi

web=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
repo=$(cd "$web/../.." && pwd)
plugins=("$repo"/extensions/*/src/rb2/*/ui/package.json)

for pkg in "$web/packages/agui" "$web/packages/agui-react" "$web/packages/chat" "${plugins[@]%/package.json}"; do
    [[ -f "$pkg/dist/index.js" && -f "$pkg/dist/index.d.ts" ]] || {
        echo "smoke: $pkg has no dist — run \`npm run build:lib\` first" >&2
        exit 1
    }
done

work=$(mktemp -d -t ragbits-consumer-smoke.XXXXXX)
trap 'rm -rf "$work"' EXIT

tarball() {
    (cd "$1" && npm pack --ignore-scripts --silent --pack-destination "$work")
}
agui_tgz=$(tarball "$web/packages/agui")
agui_react_tgz=$(tarball "$web/packages/agui-react")
chat_tgz=$(tarball "$web/packages/chat")
plugin_names=()
for manifest in "${plugins[@]}"; do
    name=$(node -p 'require(process.argv[1]).name' "$manifest")
    [[ "$name" == @ragbits/* ]] || { echo "unexpected plugin name: $name" >&2; exit 1; }
    plugin_names+=("$name")
    tgz=$(tarball "${manifest%/package.json}")
    printf '    "%s": "file:./%s",\n' "$name" "$tgz" >> "$work/plugins.fragment"
    printf "registerChatPlugin((await import('%s')).default)\n" "$name" >> "$work/plugins.ts"
done
cd "$work"

cat > package.json <<JSON
{
  "name": "ragbits-consumer-smoke",
  "private": true,
  "type": "module",
  "dependencies": {
    "@ragbits/agui": "file:./$agui_tgz",
    "@ragbits/agui-react": "file:./$agui_react_tgz",
    "@ragbits/chat": "file:./$chat_tgz",
$(cat plugins.fragment)
    "react": "^19.1.0",
    "react-dom": "^19.1.0"
  },
  "devDependencies": {
    "@types/react": "^19.1.0",
    "@types/react-dom": "^19.1.0",
    "typescript": "^5.8.0"
  }
}
JSON

cat > consumer.ts <<'TS'
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import { HistoryClient } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'

export const widget: typeof ChatWidget = ChatWidget
export const client = new HistoryClient({ baseUrl: 'http://localhost:8100' })
export const icon: typeof Icon = Icon
TS
cat plugins.ts >> consumer.ts

cat > consumer.mjs <<'JS'
import { ChatWidget, ChatPopup, registerChatPlugin } from '@ragbits/chat'

const check = (ok, what) => {
    if (!ok) {
        console.error(`smoke: ${what}`)
        process.exit(1)
    }
}
check(typeof ChatWidget === 'function', 'ChatWidget is not a function')
check(typeof ChatPopup === 'function', 'ChatPopup is not a function')
for (const name of process.argv.slice(2)) {
    const { default: plugin } = await import(name)
    check(plugin?.name === name.slice('@ragbits/'.length).replaceAll('-', '_'), `${name} has an unexpected plugin name`)
    if (name === '@ragbits/settings') check(typeof plugin.Ui === 'function', 'settings plugin has no Ui')
    registerChatPlugin(plugin)
}
// The stylesheet exports resolve to real files in the dist.
for (const css of ['@ragbits/agui-react/theme.css', '@ragbits/agui-react/themes/deepsense.css']) {
    const url = new URL(import.meta.resolve(css))
    check(url.pathname.includes('/dist/'), `${css} does not resolve into dist/ (${url.pathname})`)
}
console.log('smoke: runtime imports ok')
JS

npm install --ignore-scripts --no-audit --no-fund --loglevel=error

for resolution in bundler node16; do
    cat > tsconfig.json <<JSON
{
  "compilerOptions": {
    "target": "ES2022",
    "lib": ["ES2022", "DOM"],
    "module": "$( [[ $resolution == bundler ]] && echo ESNext || echo Node16 )",
    "moduleResolution": "$resolution",
    "jsx": "react-jsx",
    "strict": true,
    "skipLibCheck": true,
    "noEmit": true
  },
  "files": ["consumer.ts"]
}
JSON
    ./node_modules/.bin/tsc -p tsconfig.json
    echo "smoke: typecheck ok (moduleResolution: $resolution)"
done

node consumer.mjs "${plugin_names[@]}"

if [[ -n "$output" ]]; then
    cp "$work"/*.tgz "$output/"
fi
