#!/usr/bin/env node
/**
 * The one library build every `@ragbits/*` package and every extension web surface runs:
 * ESM into `dist/`, one file per entry, type declarations beside it, stylesheets copied
 * verbatim. Consumers outside this repo — an npm workspace over a git submodule today, a
 * registry later — import the packages through their `exports`, which point at this output;
 * the apps in this workspace keep importing sources through Vite aliases.
 *
 * Invoked from the package directory (`npm run build` in any of them). It lives here, under the
 * workspace root, rather than as a `vite.config.ts` per package, because the extension UIs are
 * workspace members *outside* this directory (`../../extensions/<ext>/src/<pkg>/ui`) — Node resolves
 * packages by walking up from the importing file, and from there it never reaches this
 * workspace's `node_modules`. From here it does; in a consumer's workspace, where the whole
 * repo is a subtree, both walks end at the consumer's root.
 *
 * The package's `exports` field is the build spec: every target under `./dist/` is either an
 * entry (`./dist/<name>.js` ← `src/<name>.ts[x]` or `src/<name>/index.ts[x]`) or a file copied
 * from the same path under `src/` (`./dist/theme.css` ← `src/theme.css`).
 *
 * Every bare specifier is external: the packages depend on each other and on react by name,
 * and the consumer's bundler resolves them, so nothing is duplicated into a dist.
 */
import { copyFileSync, existsSync, mkdirSync, readFileSync } from 'node:fs'
import { dirname, isAbsolute, join, relative } from 'node:path'
import { build } from 'vite'
import dts from 'vite-plugin-dts'

const root = process.cwd()
const pkg = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'))

/** Every distinct `./dist/...` target named by `exports` (conditions flattened). */
function distTargets(exports) {
    const targets = new Set()
    const visit = (value) => {
        if (typeof value === 'string') {
            if (value.startsWith('./dist/')) targets.add(value.slice('./dist/'.length))
        } else if (value && typeof value === 'object') {
            Object.values(value).forEach(visit)
        }
    }
    visit(exports)
    return [...targets]
}

const entries = {}
const copies = []
for (const target of distTargets(pkg.exports ?? {})) {
    if (target.endsWith('.d.ts')) continue
    if (target.endsWith('.js')) {
        const name = target.slice(0, -'.js'.length)
        const candidates = ['.ts', '.tsx', '/index.ts', '/index.tsx'].map((ext) => join(root, 'src', name + ext))
        const source = candidates.find((path) => existsSync(path))
        if (!source) {
            throw new Error(`${pkg.name}: export ./dist/${target} has no source among ${candidates.map((c) => relative(root, c)).join(', ')}`)
        }
        entries[name] = source
    } else {
        copies.push(target)
    }
}
if (Object.keys(entries).length === 0) {
    throw new Error(`${pkg.name}: no ./dist/*.js target in "exports" — nothing to build`)
}

/**
 * Give relative specifiers in an emitted declaration the `.js` extension Node-style resolution
 * insists on. The sources import extensionless (`./events`), which the bundler resolution used in
 * this workspace accepts and `moduleResolution: node16` does not — and a consumer chooses theirs.
 * The dist mirrors `src/`, so each specifier is checked against the source tree.
 */
function withExtensions(declarationPath, content) {
    const sourceDir = join(root, 'src', relative(join(root, 'dist'), dirname(declarationPath)))
    return content.replace(/(from\s+|import\s*\(\s*)(['"])(\.[^'"]*)\2/g, (whole, lead, quote, spec) => {
        if (/\.(js|json|css)$/.test(spec)) return whole
        const isFile = ['.ts', '.tsx', '.d.ts'].some((ext) => existsSync(join(sourceDir, spec + ext)))
        const isDir = !isFile && ['.ts', '.tsx'].some((ext) => existsSync(join(sourceDir, spec, 'index' + ext)))
        if (!isFile && !isDir) return whole
        return `${lead}${quote}${spec}${isDir ? '/index' : ''}.js${quote}`
    })
}

/** Copy the static files a bundle does not carry (stylesheets exported as-is) into the dist. */
const copyToDist = {
    name: 'ragbits-copy-to-dist',
    closeBundle() {
        for (const file of copies) {
            const target = join(root, 'dist', file)
            mkdirSync(dirname(target), { recursive: true })
            copyFileSync(join(root, 'src', file), target)
        }
    },
}

await build({
    root,
    configFile: false,
    logLevel: 'warn',
    plugins: [
        dts({
            root,
            include: ['src'],
            exclude: ['**/__tests__/**'],
            entryRoot: join(root, 'src'),
            // Keep `@ragbits/*` as written: the tsconfig `paths` that point them at sources are
            // a checkout convenience, and a consumer resolves the names through npm.
            pathsToAliases: false,
            beforeWriteFile: (filePath, content) => ({ filePath, content: withExtensions(filePath, content) }),
        }),
        copyToDist,
    ],
    build: {
        outDir: join(root, 'dist'),
        emptyOutDir: true,
        target: 'es2022',
        sourcemap: true,
        minify: false,
        copyPublicDir: false,
        lib: { entry: entries, formats: ['es'] },
        rollupOptions: {
            external: (id) => !id.startsWith('.') && !isAbsolute(id) && !id.startsWith('\0'),
            output: {
                // Stable names, so an import map or a stack trace reads.
                entryFileNames: '[name].js',
                chunkFileNames: 'chunks/[name]-[hash].js',
            },
        },
    },
})
console.log(`${pkg.name}: built dist/ (${Object.keys(entries).join(', ')}${copies.length ? `; copied ${copies.join(', ')}` : ''})`)
