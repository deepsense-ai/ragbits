import perspective from '@finos/perspective'
import perspective_viewer from '@finos/perspective-viewer'
import type * as psp from '@finos/perspective'
import SERVER_WASM from '@finos/perspective/dist/wasm/perspective-server.wasm?url'
import CLIENT_WASM from '@finos/perspective-viewer/dist/wasm/perspective-viewer.wasm?url'
let engine: Promise<psp.Client> | null = null
export function ensureEngine(): Promise<psp.Client> {
  engine ??= Promise.all([
    perspective.init_server(fetch(SERVER_WASM)),
    perspective_viewer.init_client(fetch(CLIENT_WASM)),
  ]).then(() => perspective.worker())
  return engine
}
