#!/usr/bin/env node
/**
 * Installs `@ragbits/*` packages from a commit into an empty project, as a host app that needs an
 * unreleased change does, and imports them. Fails when a new npm or a new package breaks that.
 *
 *   node scripts/git-install-smoke.mjs [repository [sha]]
 *
 * By default it takes HEAD of this checkout. CI passes the GitHub address, which npm handles in
 * different code. Needs npm 11.13, the first where `allow-git=root` lets a project's own git
 * dependencies through.
 */
import { execFileSync } from 'node:child_process'
import { existsSync, globSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const web = fileURLToPath(new URL('..', import.meta.url))
const repo = resolve(web, '../..')
const readJson = (path) => JSON.parse(readFileSync(path, 'utf8'))
const output = (command, args, cwd = repo) => execFileSync(command, args, { cwd, encoding: 'utf8' }).trim()

// Every published package needs `prepare`, or it installs without `dist`. Installing all of them
// here would take minutes, so the rest are only checked for the script.
const directories = {}
const peers = {}
for (const pattern of readJson(join(web, 'package.json')).workspaces) {
    for (const manifest of globSync(`${pattern}/package.json`, { cwd: web })) {
        const directory = resolve(web, dirname(manifest))
        const { name, private: internal, scripts, peerDependencies } = readJson(join(directory, 'package.json'))
        if (internal) continue
        const expected = `node ${relative(directory, join(web, 'scripts/prepare-from-git.mjs'))}`
        if (scripts?.prepare !== expected) {
            throw new Error(`${name} cannot be installed from git: add "prepare": "${expected}" to its scripts`)
        }
        directories[name] = relative(repo, directory)
        peers[name] = peerDependencies
    }
}

function released(spec) {
    try {
        execFileSync('npm', ['view', spec, 'version'], { encoding: 'utf8', stdio: 'pipe' })
        return true
    } catch (error) {
        if (error.stderr?.includes('E404')) return false
        throw error
    }
}

console.log(`git install: ${Object.keys(directories).length} packages have the prepare script`)

const [repository = pathToFileURL(repo).href, sha = output('git', ['rev-parse', 'HEAD'])] = process.argv.slice(2)
// The chat and the two packages it depends on come from the same commit: the released ones may lack
// what this commit's chat imports from them.
const names = ['@ragbits/agui', '@ragbits/agui-react', '@ragbits/chat']
const extension = '@ragbits/skills'
// npm prepares an extension on its own, outside this workspace, and takes its peers from the registry.
// Between the commit that sets a new version and its release they are not there.
const chat = `@ragbits/chat@${peers[extension]['@ragbits/chat']}`
if (released(chat)) names.push(extension)
else console.log(`::warning::git install: skipped ${extension}, ${chat} is not on npm yet`)

const work = mkdtempSync(join(tmpdir(), 'ragbits-git-install-'))
try {
    const dependencies = Object.fromEntries(
        names.map((name) => [name, `git+${repository}#${sha}::path:${directories[name]}`]),
    )
    writeFileSync(
        join(work, 'package.json'),
        JSON.stringify({ private: true, type: 'module', dependencies: { ...dependencies, react: '^19.1.0', 'react-dom': '^19.1.0' } }),
    )
    writeFileSync(join(work, '.npmrc'), 'allow-git=root\n') // npm 12 refuses git dependencies without it
    console.log(`git install: npm ${output('npm', ['--version'], work)}, ${repository}#${sha}`)
    // An empty cache, so nothing prepared by an earlier run is reused.
    const npm = (command) =>
        execFileSync('npm', [command, '--no-audit', '--no-fund', '--cache', join(work, '.cache')], { cwd: work, stdio: 'inherit' })
    npm('install')
    rmSync(join(work, '.cache'), { recursive: true })
    npm('ci')

    for (const name of names) {
        if (!existsSync(join(work, 'node_modules', name, 'dist/index.d.ts'))) throw new Error(`${name} has no type declarations`)
    }
    writeFileSync(
        join(work, 'check.mjs'),
        `import { registerChatPlugin } from '@ragbits/chat'
for (const name of process.argv.slice(2)) {
    const { default: plugin } = await import(name)
    if (!plugin?.name) throw new Error(name + ' does not export a plugin')
    registerChatPlugin(plugin)
}
`,
    )
    execFileSync('node', ['check.mjs', ...names.filter((name) => name === extension)], { cwd: work, stdio: 'inherit' })
    console.log(`git install: ok (${names.join(', ')})`)
} finally {
    rmSync(work, { recursive: true, force: true })
}
