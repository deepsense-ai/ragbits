import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

const here = (path: string) => fileURLToPath(new URL(path, import.meta.url))

export default defineConfig({
    plugins: [react(), tailwindcss()],
    resolve: {
        alias: [
            {
                find: '@ragbits/agui/fixtures',
                replacement: here('../../packages/agui/src/fixtures/index.ts'),
            },
            {
                find: '@ragbits/agui',
                replacement: here('../../packages/agui/src/index.ts'),
            },
            {
                find: '@ragbits/agui-react',
                replacement: here('../../packages/agui-react/src/index.ts'),
            },
        ],
    },
})
