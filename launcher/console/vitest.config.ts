import { defineConfig } from 'vitest/config'

import { aguiAliases, channelDeps } from './vite.config'

export default defineConfig({
    resolve: { alias: aguiAliases, dedupe: channelDeps },
    test: {
        environment: 'jsdom',
        setupFiles: ['./vitest.setup.ts'],
        include: ['src/**/*.test.{ts,tsx}'],
    },
})
