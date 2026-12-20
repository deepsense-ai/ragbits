// Resolve export stars and re-exports with the same compiler as the workspace.
import { existsSync, globSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const web = fileURLToPath(new URL('../', import.meta.url))
const output = resolve(web, '../../contract/public-api/typescript.txt')
const entries = new Map()
const manifests = globSync(['packages/*/package.json', '../../extensions/*/src/rb2/*/ui/package.json'], { cwd: web })
for (const path of manifests) {
    const dir = dirname(resolve(web, path))
    const pkg = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
    for (const [key, spec] of Object.entries(pkg.exports)) {
        if (!spec.types) continue
        const subpath = key.slice(1)
        const base = join(dir, 'src', subpath, 'index')
        const file = ['.ts', '.tsx'].map(ext => base + ext).find(existsSync)
        if (!file) throw new Error(`Missing source entry for ${pkg.name}${subpath}`)
        entries.set(pkg.name + subpath, file)
    }
}
const config = ts.readConfigFile(join(web, 'tsconfig.base.json'), ts.sys.readFile)
const { options } = ts.parseJsonConfigFileContent(config.config, ts.sys, web)
const program = ts.createProgram([...entries.values()], options)
const checker = program.getTypeChecker()
const lines = []
for (const name of [...entries.keys()].sort()) {
    const source = program.getSourceFile(entries.get(name))
    const symbol = checker.getSymbolAtLocation(source)
    const names = checker.getExportsOfModule(symbol).map(item => item.name).sort()
    lines.push(`[${name}]`, ...names, '')
}
const rendered = lines.join('\n')
if (process.argv.includes('--check')) {
    if (!existsSync(output) || readFileSync(output, 'utf8') !== rendered) {
        throw new Error('Public TypeScript exports changed. Run node scripts/public-api.mjs and review the diff.')
    }
} else {
    writeFileSync(output, rendered)
}
