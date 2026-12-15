// Browser entry for the Python wheel. Keep npm's ESM and declarations separate.
// The host supplies the exact React, context and store instances used by the widget.
import { mkdir, writeFile, rm } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import tailwindcss from '@tailwindcss/vite'

const web = fileURLToPath(new URL('../', import.meta.url))
const shared = {
    react: 'globalThis.__ragbitsV1.react',
    'react/jsx-runtime': 'globalThis.__ragbitsV1.jsx',
    'react-dom': 'globalThis.__ragbitsV1.dom',
    '@ragbits/agui': 'globalThis.__ragbitsV1.agui',
    '@ragbits/agui-react': 'globalThis.__ragbitsV1.components',
    '@ragbits/chat': 'globalThis.__ragbitsV1.chat',
}

export async function buildRuntime(root) {
    const outDir = join(root, 'dist/runtime')
    const entry = join(root, 'dist/runtime-entry.js')
    const css = join(root, 'dist/runtime-entry.css')
    await mkdir(join(root, 'dist'), { recursive: true })
    try {
        await writeFile(entry, "import './runtime-entry.css'\nexport { default } from '../src/index'\n")
        // Generate only utilities used by this extension, without a second preflight.
        await writeFile(css, `@reference "${web}node_modules/tailwindcss/index.css";
@reference "${web}packages/agui-react/src/theme.css";
@tailwind utilities;
@source "../src";
`)
        await build({
            root, configFile: false, logLevel: 'warn',
            plugins: [tailwindcss()],
            esbuild: { jsx: 'automatic', tsconfigRaw: '{}' },
            build: {
                outDir, emptyOutDir: true, copyPublicDir: false, target: 'es2022',
                lib: { entry, name: 'plugin', formats: ['iife'], fileName: () => 'index.js', cssFileName: 'style' },
                rollupOptions: {
                    external: Object.keys(shared),
                    output: {
                        globals: shared, exports: 'default',
                        // The IIFE is local to this ES module. No shared plugin-name global.
                        footer: 'export default plugin;',
                    },
                },
            },
        })
    } finally {
        await Promise.all([rm(entry, { force: true }), rm(css, { force: true })])
    }
    await writeFile(join(outDir, 'manifest.json'), JSON.stringify({ apiVersion: 1 }))
    console.log('Built runtime module:', root)
}

if (resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
    for (const dir of process.argv.slice(2)) await buildRuntime(resolve(dir))
}
