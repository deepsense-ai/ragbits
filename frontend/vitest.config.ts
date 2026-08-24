import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitest/config'

const here = (path: string) => fileURLToPath(new URL(path, import.meta.url))

export default defineConfig({
    server: {
        // Extension UI sources/tests live inside their Python packages (../packages).
        fs: { allow: [here('..')] },
    },
    resolve: {
        // Extension UI modules and tests live outside this workspace root; resolve their
        // package imports from this workspace's node_modules.
        dedupe: [
            'react',
            'react-dom',
            '@testing-library/react',
            '@testing-library/dom',
            '@testing-library/jest-dom',
        ],
        alias: [
            {
                find: '@ragbits/agui/fixtures',
                replacement: here('./packages/agui/src/fixtures/index.ts'),
            },
            {
                find: '@ragbits/agui',
                replacement: here('./packages/agui/src/index.ts'),
            },
            {
                find: '@ragbits/agui-react',
                replacement: here('./packages/agui-react/src/index.ts'),
            },
            {
                find: '@ragbits/chat',
                replacement: here('./packages/chat/src/index.ts'),
            },
        ],
    },
    test: {
        environment: 'jsdom',
        setupFiles: ['./vitest.setup.ts'],
        include: [
            'packages/*/__tests__/**/*.test.{ts,tsx}',
            // `.tsx` too: the console's component tests render real markup, which is the only way
            // to assert things like "this control does not navigate".
            'apps/admin/src/**/*.test.{ts,tsx}',
            // Extension UI tests live with their serve extensions, inside the Python packages.
            '../packages/*/src/*/ui/__tests__/**/*.test.{ts,tsx}',
        ],
    },
})
