// Use the workspace compiler on the source entry points so a clean checkout needs no dist/.
import { existsSync, globSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const web = fileURLToPath(new URL('../', import.meta.url))
// Resolve ambient type packages from this workspace even when invoked from the repository root.
process.chdir(web)
const output = resolve(web, '../../contract/public-api/typescript.txt')
const entries = new Map()
const manifests = globSync(['packages/*/package.json', '../../extensions/*/src/rb2/*/ui/package.json'], { cwd: web })
for (const path of manifests.sort()) {
    const dir = dirname(resolve(web, path))
    const pkg = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
    for (const [key, spec] of Object.entries(pkg.exports)) {
        if (!spec.types) continue
        const name = pkg.name + key.slice(1)
        const base = join(dir, spec.types.replace(/^\.\/dist\//, 'src/').replace(/\.d\.ts$/, ''))
        const file = ['.ts', '.tsx'].map(ext => base + ext).find(existsSync)
        if (!file) throw new Error(`Missing source entry for ${name}`)
        entries.set(name, file)
    }
}
const config = ts.readConfigFile(join(web, 'tsconfig.base.json'), ts.sys.readFile)
const { options } = ts.parseJsonConfigFileContent(config.config, ts.sys, web)
const program = ts.createProgram([...entries.values()], {
    ...options,
    types: ['vite/client'],
    declaration: true,
    emitDeclarationOnly: true,
    noEmit: false,
    noEmitOnError: true,
    removeComments: true,
    newLine: ts.NewLineKind.LineFeed,
})
const checker = program.getTypeChecker()
const lines = []
for (const name of [...entries.keys()].sort()) {
    const source = program.getSourceFile(entries.get(name))
    const symbol = checker.getSymbolAtLocation(source)
    const names = checker.getExportsOfModule(symbol).map(item => item.name).sort()
    lines.push(`[${name}]`, ...names, '')
}

// Declaration emit preserves overloads, inferred return types, generic constraints and class members.
// Follow imports in declarations only. A module used solely inside function bodies is not public.
const declarations = new Map()
const result = program.emit(undefined, (_path, text, _bom, _error, [source]) => {
    declarations.set(source.fileName, text)
})
if (result.emitSkipped || result.diagnostics.length) {
    throw new Error(ts.formatDiagnostics(result.diagnostics, ts.createCompilerHost(options)))
}
const reachable = new Set(entries.values())
for (const file of reachable) {
    const text = declarations.get(file)
    if (!text) throw new Error(`Missing declaration for ${file}`)
    for (const { fileName } of ts.preProcessFile(text).importedFiles) {
        if (!fileName.startsWith('.') || fileName.endsWith('.css')) continue
        const { resolvedModule } = ts.resolveModuleName(fileName, file, options, ts.sys)
        if (!resolvedModule) throw new Error(`Cannot resolve ${fileName} from ${file}`)
        reachable.add(resolvedModule.resolvedFileName)
    }
}
for (const file of [...reachable].sort()) {
    const name = relative(resolve(web, '../..'), file).replaceAll('\\', '/')
    const declaration = declarations.get(file).replace(/^    private .*;\n/gm, '').trimEnd()
    lines.push(`[${name}]`, declaration, '')
}
const rendered = lines.join('\n')
if (process.argv.includes('--check')) {
    if (!existsSync(output) || readFileSync(output, 'utf8') !== rendered) {
        throw new Error('Public TypeScript API changed. Run node scripts/public-api.mjs and review the diff.')
    }
} else {
    writeFileSync(output, rendered)
}
