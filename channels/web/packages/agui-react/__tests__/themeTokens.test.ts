/**
 * Theme token invariants, checked against the stylesheets themselves.
 *
 * These exist because of a bug that shipped twice. Recessed panels — code blocks, JSON views,
 * table headers, attachment chips — used to fill with `--agui-bg`, which reads as "the page".
 * That works only while a theme's page and its cards are different colors. Both `ragbits` and
 * `ragbits` are white-on-white in their light halves, so those fills were invisible: inline code
 * in every assistant message had no background at all.
 *
 * The fix was `--agui-surface-sunken`, a third tone. The trap it introduces is the mirror image:
 * a theme that redefines `--agui-surface` for a dark palette but forgets `--agui-surface-sunken`
 * inherits the *light* default and paints a pale gray block on a black page. So: any block that
 * redefines one of the surface tones must redefine them all, and they must actually differ.
 */
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const STYLES = join(__dirname, '../src/styles')

const SOURCES = [
    join(STYLES, 'base.css'),
    ...readdirSync(join(STYLES, 'themes'))
        .filter((name) => name.endsWith('.css'))
        .map((name) => join(STYLES, 'themes', name)),
]

interface Block {
    file: string
    selector: string
    tokens: Map<string, string>
}

/** Every top-level `selector { … }` block that declares at least one `--agui-*` custom property. */
function tokenBlocks(file: string): Block[] {
    const css = readFileSync(file, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
    const blocks: Block[] = []
    for (const match of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
        const tokens = new Map<string, string>()
        for (const decl of match[2].matchAll(/(--agui-[\w-]+)\s*:\s*([^;]+);/g)) {
            tokens.set(decl[1], decl[2].trim())
        }
        if (tokens.size > 0) {
            blocks.push({
                file: file.split('/').pop()!,
                selector: match[1].trim().replace(/\s+/g, ' '),
                tokens,
            })
        }
    }
    return blocks
}

const SURFACES = ['--agui-bg', '--agui-surface', '--agui-surface-sunken']

const blocks = SOURCES.flatMap(tokenBlocks)

describe('theme tokens', () => {
    it('finds the themes it means to check', () => {
        const files = new Set(blocks.map((b) => b.file))
        expect(files).toContain('base.css')
        expect(files).toContain('ragbits.css')
        expect(files).toContain('ragbits.css')
    })

    it.each(
        blocks.filter((b) => SURFACES.some((token) => b.tokens.has(token)))
    )('$file — $selector defines every surface tone', (block) => {
        // Redefining one without the others leaves the rest inherited from a palette that may be
        // the opposite brightness.
        for (const token of SURFACES) {
            expect(block.tokens.get(token)).toBeDefined()
        }
    })

    it.each(
        blocks.filter((b) => b.tokens.has('--agui-surface-sunken'))
    )('$file — $selector keeps its surfaces distinguishable', (block) => {
        const sunken = block.tokens.get('--agui-surface-sunken')
        // A recessed panel that matches the card it sits on is a panel nobody can see.
        expect(sunken).not.toBe(block.tokens.get('--agui-surface'))
    })

    it.each(blocks.filter((b) => b.tokens.has('--agui-accent')))(
        '$file — $selector pairs its accent with a contrast tone',
        (block) => {
            // Text on an accent fill reads from `--agui-accent-contrast`; a theme that moves the
            // accent to a lighter shade has to move its contrast tone too (ragbits's dark half flips
            // it to near-black, because white on that violet fails contrast).
            expect(block.tokens.get('--agui-accent-contrast')).toBeDefined()
        }
    )
})
