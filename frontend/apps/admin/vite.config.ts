import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Where the launcher lives when this app runs under `vite dev`. In production the launcher serves
// the built dist itself, so every path below is same-origin and none of this proxying applies.
const launcher = process.env.VITE_LAUNCHER_URL ?? 'http://127.0.0.1:8000'

export default defineConfig({
    plugins: [react()],
    base: '/deepsense/admin/',
    build: {
        // Perspective's WASM modules and viewer element (the analytics page) need a modern
        // baseline — this is what upstream's own Vite example sets, and the default ('modules')
        // is older than what they emit.
        target: 'esnext',
    },
    server: {
        proxy: {
            // The launcher's own API: which agents exist, their health, users, overview.
            '/ragbits/api': launcher,
            // `/{agent}/api/...` — the launcher's reverse proxy to each agent server, which is how
            // the analytics page reads a project's fact tables. A regex rather than a prefix
            // because the agent name is whatever it was registered as; excluding `@` and `.` keeps
            // Vite's own `/@vite/`, `/@id/` and asset paths out of it.
            '^/[^/@.]+/api/': launcher,
        },
    },
})
