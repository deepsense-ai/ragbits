import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// The web channel’s timeline, rendering a conversation the launcher read from the project’s host.
// The packages are consumed as TypeScript source (their `main` is `src/index.ts`), exactly as the
// chat app consumes them through its npm workspace — this console is not in that workspace, so it
// reaches them by alias instead. Their own runtime deps (dompurify, marked) are listed in this
// app's package.json; if agui-react grows another, it has to be added here too.
const channelPackage = (name: string) =>
    fileURLToPath(new URL(`../../channels/web/packages/${name}/src`, import.meta.url))

// Where the launcher lives when this app runs under `vite dev`. In production the launcher serves
// the built dist itself, so every path below is same-origin and none of this proxying applies.
const launcher = process.env.VITE_LAUNCHER_URL ?? 'http://127.0.0.1:8000'

export const aguiAliases = {
    '@ragbits-ext/pets/style.css': fileURLToPath(new URL('../../extensions/rb2-pets/src/rb2/pets/ui/src/style.css', import.meta.url)),
    '@ragbits-ext/pets': fileURLToPath(new URL('../../extensions/rb2-pets/src/rb2/pets/ui/src/index.tsx', import.meta.url)),
    '@ragbits/chat': channelPackage('chat'),
    '@ragbits/agui-react': channelPackage('agui-react'),
    '@ragbits/agui': channelPackage('agui'),
}

// The aliased sources sit outside this app's tree, so their own imports have no `node_modules` to
// walk up to. Resolving these from the app's root is what makes them find the copies listed in this
// app's package.json — and, for react, what keeps there being exactly one.
export const channelDeps = ['react', 'react-dom', 'dompurify', 'marked']

export default defineConfig({
    plugins: [react()],
    resolve: { alias: aguiAliases, dedupe: channelDeps },
    base: '/admin/',
    build: {
        // Perspective's WASM modules and viewer element (the analytics page) need a modern
        // baseline — this is what upstream's own Vite example sets, and the default ('modules')
        // is older than what they emit.
        target: 'esnext',
    },
    // The same baseline for `vite dev`: its dependency pre-bundle otherwise refuses Perspective's
    // top-level `await` and the dev server never starts.
    optimizeDeps: { esbuildOptions: { target: 'esnext' } },
    server: {
        proxy: {
            // The launcher's own API: which agents exist, their health, users, overview.
            '/api': launcher,
            // `/{agent}/api/...` — the launcher's reverse proxy to each agent server, which is how
            // the analytics page reads a project's fact tables. A regex rather than a prefix
            // because the agent name is whatever it was registered as; excluding `@` and `.` keeps
            // Vite's own `/@vite/`, `/@id/` and asset paths out of it.
            '^/[^/@.]+/api/': launcher,
        },
    },
})
