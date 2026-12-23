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
        expect(read?.fields).toEqual({ description: 'When money is owed.', argumentHint: '[order id]', mode: 'both', worksIn: null, tags: [], body: 'Refund order $0.\n' })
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
        expect(readSkillMd('description: not frontmatter\n\nBody\n')?.fields).toEqual({ description: '', argumentHint: '', mode: 'both', worksIn: null, tags: [], body: 'description: not frontmatter\n\nBody\n' })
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
            expect(readSkillMd(text)?.fields).toEqual({ description: 'd: with colon # and hash', argumentHint: '', mode, worksIn: null, tags: [], body: 'Body\n' })
        }
    })
})

const WITH_METADATA = `---
description: Deploys.
metadata:
  team: ops   # who answers
  works_in: app_only
  restricted: true
  owners:
    - ana
model: sonnet
---
Ship it.
`

describe('metadata.works_in and metadata.tags', () => {
    it('reads both from a metadata block, tags split at commas', () => {
        const read = readSkillMd(WITH_METADATA.replace('  restricted: true\n', '  restricted: true\n  tags: "Dev, Data"\n'))
        expect(read?.fields).toMatchObject({ worksIn: 'app_only', tags: ['Dev', 'Data'] })
    })

    it('reads an unknown works_in as not chosen, and no metadata as neither', () => {
        expect(readSkillMd('---\ndescription: x\nmetadata:\n  works_in: sometimes\n---\nBody\n')?.fields.worksIn).toBeNull()
        expect(readSkillMd('---\ndescription: x\n---\nBody\n')?.fields).toMatchObject({ worksIn: null, tags: [] })
    })

    it('changes only its own keys and keeps every other metadata line byte for byte', () => {
        const read = readSkillMd(WITH_METADATA)!
        expect(writeSkillMd(read, read.fields)).toBe(WITH_METADATA)
        const text = writeSkillMd(read, { ...read.fields, worksIn: 'everywhere', tags: ['Dev', 'Data'] })
        expect(text).toBe(WITH_METADATA.replace('  works_in: app_only\n', '  works_in: everywhere\n').replace('    - ana\n', '    - ana\n  tags: Dev, Data\n'))
        expect(readSkillMd(text)?.fields).toMatchObject({ worksIn: 'everywhere', tags: ['Dev', 'Data'] })
        const cleared = writeSkillMd(readSkillMd(text)!, { ...read.fields, worksIn: null, tags: [] })
        expect(cleared).toBe(WITH_METADATA.replace('  works_in: app_only\n', ''))
    })

    it('adds a metadata block when there is none, and removes it when it is left empty', () => {
        const read = readSkillMd('---\ndescription: x\n---\nBody\n')!
        const text = writeSkillMd(read, { ...read.fields, worksIn: 'outside_app', tags: ['HR'] })
        expect(text).toBe('---\ndescription: x\nmetadata:\n  works_in: outside_app\n  tags: HR\n---\nBody\n')
        expect(writeSkillMd(readSkillMd(text)!, { ...read.fields, worksIn: null, tags: [] })).toBe('---\ndescription: x\n---\nBody\n')
        const bare = readSkillMd('Body\n')!
        expect(writeSkillMd(bare, { ...bare.fields, tags: ['Dev'] })).toBe('---\nmetadata:\n  tags: Dev\n---\nBody\n')
    })

    it('reads a one-line metadata mapping and turns it into a block only when one of the two changes', () => {
        const flow = '---\ndescription: x\nmetadata: {restricted: true, tags: "Dev, Data"}\n---\nBody\n'
        const read = readSkillMd(flow)!
        expect(read.fields.tags).toEqual(['Dev', 'Data'])
        expect(writeSkillMd(read, { ...read.fields, description: 'y' })).toBe(flow.replace('description: x', 'description: y'))
        expect(writeSkillMd(read, { ...read.fields, tags: ['Dev'] })).toBe('---\ndescription: x\nmetadata:\n  restricted: true\n  tags: Dev\n---\nBody\n')
    })

    it.each([
        '---\nmetadata:\n  tags: [Dev, Data]\n---\nBody\n',
        '---\nmetadata:\n  tags: Dev\n    Data\n---\nBody\n',
        '---\nmetadata:\n  works_in: everywhere\n  works_in: app_only\n---\nBody\n',
        '---\nmetadata: {tags: [Dev]}\n---\nBody\n',
        '---\nmetadata: plain\n---\nBody\n',
    ])('uses the text editor when the two keys are not one plain line each: %j', (text) => {
        expect(readSkillMd(text)).toBeNull()
    })
})

describe('comment lines and colons', () => {
    it('finds tags after a column-0 comment inside the metadata block and rewrites that line', () => {
        const text = '---\ndescription: x\nmetadata:\n  team: ops\n# kept\n  tags: Dev\n---\nBody\n'
        const read = readSkillMd(text)!
        expect(read.fields.tags).toEqual(['Dev'])
        expect(writeSkillMd(read, { ...read.fields, tags: ['Data'] })).toBe(text.replace('tags: Dev', 'tags: Data'))
    })

    it('does not take a comment after the block for part of it', () => {
        const text = '---\nmetadata:\n  tags: Dev\n# about the next key\nmodel: sonnet\n---\nBody\n'
        const read = readSkillMd(text)!
        expect(writeSkillMd(read, { ...read.fields, worksIn: 'app_only' })).toBe(
            '---\nmetadata:\n  tags: Dev\n  works_in: app_only\n# about the next key\nmodel: sonnet\n---\nBody\n'
        )
    })

    it.each(['Use when:', 'Note: see below:', 'a: b'])('quotes a value with a colon that YAML would read as a mapping: %j', (value) => {
        const read = readSkillMd('---\ndescription: x\n---\nBody\n')!
        const text = writeSkillMd(read, { ...read.fields, description: value })
        expect(text).toBe(`---\ndescription: ${JSON.stringify(value)}\n---\nBody\n`)
        expect(readSkillMd(text)?.fields.description).toBe(value)
    })
})

describe('the body after the closing fence', () => {
    it('drops the blank line that follows the fence and puts it back on save', () => {
        const read = readSkillMd(STORED)!
        expect(read.fields.body).toBe('Refund order $0.\n')
        expect(writeSkillMd(read, read.fields)).toBe(STORED)
        expect(writeSkillMd(read, { ...read.fields, body: 'New.\n' })).toBe(STORED.replace('Refund order $0.', 'New.'))
    })

    it('keeps a body that starts right after the fence as it is', () => {
        const text = '---\ndescription: x\n---\nBody\n'
        const read = readSkillMd(text)!
        expect(read.fields.body).toBe('Body\n')
        expect(writeSkillMd(read, read.fields)).toBe(text)
    })

    it('strips only one blank line, so a second one stays in the content', () => {
        const text = '---\ndescription: x\n---\n\n\nBody\n'
        const read = readSkillMd(text)!
        expect(read.fields.body).toBe('\nBody\n')
        expect(writeSkillMd(read, read.fields)).toBe(text)
    })
})
