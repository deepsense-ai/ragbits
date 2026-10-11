import perspective from '@perspective-dev/client'
import perspective_viewer from '@perspective-dev/viewer'
import type * as psp from '@perspective-dev/client'
import SERVER_WASM from '@perspective-dev/server/dist/wasm/perspective-server.wasm?url'
import CLIENT_WASM from '@perspective-dev/viewer/dist/wasm/perspective-viewer.wasm?url'
let engine: Promise<psp.Client> | null = null
export function ensureEngine(): Promise<psp.Client> {
  engine ??= Promise.all([
    perspective.init_server(fetch(SERVER_WASM)),
    perspective_viewer.init_client(fetch(CLIENT_WASM)),
  ]).then(() => perspective.worker())
  return engine
}
