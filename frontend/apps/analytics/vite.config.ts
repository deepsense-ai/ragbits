import { defineConfig } from 'vite'

// Where the launcher lives when this app runs under `vite dev`. In production the launcher serves
// the built dist itself, so every path below is same-origin and none of this proxying applies.
const launcher = process.env.VITE_LAUNCHER_URL ?? 'http://127.0.0.1:8000'

export default defineConfig({
    // The launcher serves this dist at exactly one path, so the base is absolute rather than
    // relative. Relative would break the moment the page is reached without its trailing slash
    // (`./assets/x.js` from `/ragbits/analytics` resolves to `/ragbits/assets/x.js`), and unlike the chat
    // app this one never has to work at two different prefixes.
    base: '/deepsense/analytics/',
    build: {
        // Perspective's WASM modules and viewer element need a modern baseline — this is what
        // upstream's own Vite example sets, and the default ('modules') is older than what they emit.
        target: 'esnext',
    },
    server: {
        proxy: {
            // The launcher's own API: which agents exist, and their health.
            '/ragbits': launcher,
            // `/{agent}/api/...` — the launcher's reverse proxy to each agent server. A regex rather
            // than a prefix because the agent name is whatever it was registered as; excluding `@`
            // and `.` keeps Vite's own `/@vite/`, `/@id/` and asset paths out of it.
            '^/[^/@.]+/api/': launcher,
        },
    },
})
