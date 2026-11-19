/**
 * Every colour in the shell and the extension surfaces must be a theme token.
 *
 * A Tailwind palette class (`text-red-600`), a `text-white`, a raw hex value or a `dark:`
 * variant is a colour that does not follow the widget's `data-agui-theme` / `dark` contract:
 * the palette class is the same in both halves, `dark:` keys off a class the *host* may or may
 * not put on `<html>`, and a value that is not a token cannot be retinted by a host. The
 * sidebar surfaces once carried a handful of these and showed a light sheet over a dark chat.
 *
 * The only place a literal colour belongs is a theme file, where it *defines* a token.
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import { describe, expect, it } from 'vitest'

const WEB = join(__dirname, '../..', '..')
const ROOTS = [
    join(WEB, 'packages/agui-react/src'),
    join(WEB, 'packages/chat/src'),
    ...readdirSync(join(WEB, '../../extensions'))
        .map((name) => join(WEB, '../../extensions', name, 'src/rb2'))
        .filter((dir) => exists(dir))
        .flatMap((dir) => readdirSync(dir).map((pkg) => join(dir, pkg, 'ui/src')))
        .filter((dir) => exists(dir)),
]

function exists(path: string): boolean {
    try {
        return statSync(path).isDirectory()
    } catch {
        return false
    }
}

function walk(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
        const path = join(dir, name)
        if (statSync(path).isDirectory()) return name === 'node_modules' || name === 'dist' ? [] : walk(path)
        return /\.(tsx?|css)$/.test(name) && !/\.test\.tsx?$/.test(name) ? [path] : []
    })
}

const PALETTE =
    'white|black|gray|zinc|neutral|slate|stone|red|green|blue|yellow|amber|orange|emerald|violet|purple|indigo|pink|rose|sky|cyan|teal|lime|fuchsia'
const PALETTE_CLASS = new RegExp(
    `(?<![\\w-])(bg|text|border|ring|fill|stroke|outline|divide|placeholder|decoration|shadow|from|to|via)-(${PALETTE})(-\\d{2,3})?(/\\d+)?(?![\\w-])`
)
const DARK_VARIANT = /(?<![\w-])dark:[\w-]/
const HEX = /(?<![&\w])#[0-9a-fA-F]{3,8}\b/
/** Roles that read as tokens but were never declared — they resolve to nothing. */
const PHANTOM = /(?<![\w-])(text|bg|border)-(danger|primary|secondary|muted|foreground)(?![\w-])/

const OFFENCES: Array<[string, RegExp]> = [
    ['Tailwind palette class', PALETTE_CLASS],
    ['`dark:` variant', DARK_VARIANT],
    ['phantom token', PHANTOM],
]

const files = ROOTS.flatMap(walk)

describe('colour classes', () => {
    it('finds the surfaces it means to audit', () => {
        expect(files.some((f) => f.endsWith('ChatWidget.tsx'))).toBe(true)
        expect(files.some((f) => f.includes('rb2/memory'))).toBe(true)
    })

    it.each(files.map((f) => [relative(WEB, f), f]))('%s uses theme tokens only', (_name, file) => {
        const source = readFileSync(file, 'utf8')
        const code = file.endsWith('.css')
            ? source.replace(/\/\*[\s\S]*?\*\//g, '')
            : source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
        for (const [what, pattern] of OFFENCES) {
            const hit = pattern.exec(code)
            expect(hit, `${what}: ${hit?.[0]}`).toBeNull()
        }
        // Literal colours define tokens in theme files; anywhere else they bypass them.
        const definesTokens = /styles\/(base|themes\/[\w-]+)\.css$/.test(file)
        if (!definesTokens) {
            const hit = HEX.exec(code)
            expect(hit, `raw colour: ${hit?.[0]}`).toBeNull()
        }
    })
})
