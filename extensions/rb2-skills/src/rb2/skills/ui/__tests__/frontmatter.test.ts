import { describe, expect, it } from 'vitest'
import { readSkillMd, writeSkillMd, type InvocationMode } from '../src/frontmatter'

const STORED = `---
description: When money is owed.
argument-hint: "[order id]"
allowed-tools: Bash(git *)
# the model this was tuned on
model: sonnet
---

Refund order $0.
`

describe('readSkillMd', () => {
    it('reads the fields the form owns and leaves the rest in the head', () => {
        const read = readSkillMd(STORED)
        expect(read?.fields).toEqual({ description: 'When money is owed.', argumentHint: '[order id]', mode: 'both', body: '\nRefund order $0.\n' })
    })

    it.each<[string, InvocationMode]>([
        ['', 'both'],
        ['disable-model-invocation: true\n', 'user'],
        ['user-invocable: false\n', 'agent'],
        ['user-invocable: false\ndisable-model-invocation: True\n', 'neither'],
    ])('maps the two booleans %j to a mode', (flags, mode) => {
        expect(readSkillMd(`---\ndescription: x\n${flags}---\nBody\n`)?.fields.mode).toBe(mode)
    })

    it.each([
        '---\r\ndescription: First line\r\nuser-invocable: false\r\n---\r\nBody\r\n',
        '---\ndescription: First line\n  second line\n---\nBody\n',
        '---\ndescription: First line\n\n# comment\n  second line\n---\nBody\n',
        '---\ndescription: x\nuser-invocable: no\ndisable-model-invocation: on\n---\nBody\n',
        '---\ndescription: x\ndescription: y\n---\nBody\n',
    ])('uses the lossless text editor for unsupported YAML: %j', (text) => {
        expect(readSkillMd(text)).toBeNull()
    })

    it('treats a file without a leading fence as body only', () => {
        expect(readSkillMd('description: not frontmatter\n\nBody\n')?.fields).toEqual({ description: '', argumentHint: '', mode: 'both', body: 'description: not frontmatter\n\nBody\n' })
    })

    it('refuses a head whose owned field it cannot rewrite in place', () => {
        expect(readSkillMd('---\ndescription: |\n  two\n  lines\n---\nBody\n')).toBeNull()
        expect(readSkillMd('---\ndescription: x\nno closing fence\n')).toBeNull()
    })
})

describe('writeSkillMd', () => {
    it('rewrites only the lines whose value changed, adds new ones in order, and keeps the rest byte for byte', () => {
        const read = readSkillMd(STORED)!
        const text = writeSkillMd(read, { ...read.fields, description: 'When money is owed: the checks.', mode: 'user' })
        expect(text).toBe(`---
description: "When money is owed: the checks."
argument-hint: "[order id]"
disable-model-invocation: true
allowed-tools: Bash(git *)
# the model this was tuned on
model: sonnet
---

Refund order $0.
`)
        expect(writeSkillMd(read, read.fields)).toBe(STORED)
    })

    it('drops a flag at its default and an empty hint, and builds a head for a body-only file', () => {
        const read = readSkillMd('---\ndescription: x\nuser-invocable: false\nargument-hint: "[a]"\n---\nBody\n')!
        expect(writeSkillMd(read, { ...read.fields, mode: 'both', argumentHint: '' })).toBe('---\ndescription: x\n---\nBody\n')
        const bare = readSkillMd('Body\n')!
        expect(writeSkillMd(bare, { ...bare.fields, description: 'Plain words', mode: 'agent' })).toBe('---\ndescription: Plain words\nuser-invocable: false\n---\nBody\n')
    })

    it('round-trips through the reader for every mode', () => {
        for (const mode of ['both', 'user', 'agent', 'neither'] as const) {
            const read = readSkillMd('Body\n')!
            const text = writeSkillMd(read, { ...read.fields, description: 'd: with colon # and hash', mode })
            expect(readSkillMd(text)?.fields).toEqual({ description: 'd: with colon # and hash', argumentHint: '', mode, body: 'Body\n' })
        }
    })
})
