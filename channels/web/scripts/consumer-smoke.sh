#!/usr/bin/env bash
# Prove the built output is consumable from *outside* this repo: a throwaway project in a
# temporary directory installs `@ragbits/chat` and one extension web surface from the tarballs
# `npm pack` makes of them — exactly what a registry would serve, and what `files` lets out — then
#   - typechecks a TS file importing both, with the bundler and the node16 module resolutions;
#   - imports both in plain Node and checks the exports are real values.
# Nothing from this workspace's node_modules is reachable there — every import must resolve
# through the packages' own `exports`. Run `npm run build:lib` first; `npm run smoke` does both.
set -euo pipefail

web=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
repo=$(cd "$web/../.." && pwd)
settings_ui="$repo/extensions/rb2-settings/src/rb2/settings/ui"

for pkg in "$web/packages/agui" "$web/packages/agui-react" "$web/packages/chat" "$settings_ui"; do
    [[ -f "$pkg/dist/index.js" && -f "$pkg/dist/index.d.ts" ]] || {
        echo "smoke: $pkg has no dist — run \`npm run build:lib\` first" >&2
        exit 1
    }
done

work=$(mktemp -d -t ragbits-consumer-smoke.XXXXXX)
trap 'rm -rf "$work"' EXIT

tarball() {
    (cd "$1" && npm pack --silent --pack-destination "$work")
}
agui_tgz=$(tarball "$web/packages/agui")
agui_react_tgz=$(tarball "$web/packages/agui-react")
chat_tgz=$(tarball "$web/packages/chat")
settings_tgz=$(tarball "$settings_ui")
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
    "@ragbits-ext/settings": "file:./$settings_tgz",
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
import { ChatWidget, registerChatPlugin, type ChatPlugin } from '@ragbits/chat'
import { HistoryClient } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'
import settings from '@ragbits-ext/settings'

const plugin: ChatPlugin = settings
registerChatPlugin(plugin)
export const widget: typeof ChatWidget = ChatWidget
export const client = new HistoryClient({ baseUrl: 'http://localhost:8100' })
export const icon: typeof Icon = Icon
TS

cat > consumer.mjs <<'JS'
import { ChatWidget, ChatPopup, registerChatPlugin } from '@ragbits/chat'
import settings from '@ragbits-ext/settings'

const check = (ok, what) => {
    if (!ok) {
        console.error(`smoke: ${what}`)
        process.exit(1)
    }
}
check(typeof ChatWidget === 'function', 'ChatWidget is not a function')
check(typeof ChatPopup === 'function', 'ChatPopup is not a function')
check(settings?.name === 'settings' && typeof settings.Ui === 'function', 'settings plugin has no name/Ui')
registerChatPlugin(settings)
// The stylesheet exports resolve to real files in the dist.
for (const css of ['@ragbits/agui-react/theme.css', '@ragbits/agui-react/themes/deepsense.css']) {
    const url = new URL(import.meta.resolve(css))
    check(url.pathname.includes('/dist/'), `${css} does not resolve into dist/ (${url.pathname})`)
}
console.log('smoke: runtime imports ok')
JS

npm install --no-audit --no-fund --loglevel=error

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

node consumer.mjs
