/**
 * Tiny RFC 6902 JSON Patch apply (add / replace / remove — the subset AG-UI
 * STATE_DELTA / ACTIVITY_DELTA streams use in practice). Pure: returns a new
 * document, never mutates the input. Throws on paths that cannot be resolved.
 */
import type { JsonPatchOp } from './events'

type Json = Record<string, unknown> | unknown[]

// Object keys that must never be a patch target: writing them mutates prototypes rather than data.
// Safe today only by accident of spread-cloning (the mutation lands on a clone, not
// Object.prototype); rejected explicitly so a future refactor to in-place mutation cannot silently
// reintroduce prototype pollution. The reducer's try/catch turns the throw into a visible fallback.
const FORBIDDEN_TOKENS = new Set(['__proto__', 'prototype', 'constructor'])

function decodePointer(path: string): string[] {
    if (path === '') return []
    if (!path.startsWith('/')) throw new Error(`Invalid JSON pointer: ${path}`)
    return path
        .slice(1)
        .split('/')
        .map((token) => token.replace(/~1/g, '/').replace(/~0/g, '~'))
        .map((token) => {
            if (FORBIDDEN_TOKENS.has(token)) {
                throw new Error(`Refusing to patch a forbidden key: ${token}`)
            }
            return token
        })
}

function cloneStep(node: unknown): Json {
    if (Array.isArray(node)) return [...node]
    if (node !== null && typeof node === 'object') {
        return { ...(node as Record<string, unknown>) }
    }
    throw new Error('JSON patch path traverses a non-container value')
}

function applyOne(doc: unknown, op: JsonPatchOp): unknown {
    const tokens = decodePointer(op.path)
    if (tokens.length === 0) {
        if (op.op === 'add' || op.op === 'replace') return op.value
        if (op.op === 'remove') return null
        throw new Error(`Unsupported root op: ${op.op}`)
    }

    const root = cloneStep(doc)
    let parent: Json = root
    for (let i = 0; i < tokens.length - 1; i++) {
        const key = tokens[i]
        const child = Array.isArray(parent)
            ? parent[Number(key)]
            : (parent as Record<string, unknown>)[key]
        const cloned = cloneStep(child)
        if (Array.isArray(parent)) {
            parent[Number(key)] = cloned
        } else {
            ;(parent as Record<string, unknown>)[key] = cloned
        }
        parent = cloned
    }

    const last = tokens[tokens.length - 1]
    if (Array.isArray(parent)) {
        const index = last === '-' ? parent.length : Number(last)
        if (Number.isNaN(index) || index < 0 || index > parent.length) {
            throw new Error(`Invalid array index in path: ${op.path}`)
        }
        if (op.op === 'add') parent.splice(index, 0, op.value)
        else if (op.op === 'replace') parent[index] = op.value
        else if (op.op === 'remove') parent.splice(index, 1)
        else throw new Error(`Unsupported op: ${op.op}`)
    } else {
        const obj = parent as Record<string, unknown>
        if (op.op === 'add' || op.op === 'replace') obj[last] = op.value
        else if (op.op === 'remove') delete obj[last]
        else throw new Error(`Unsupported op: ${op.op}`)
    }
    return root
}

export function applyJsonPatch(doc: unknown, patch: JsonPatchOp[]): unknown {
    return patch.reduce(applyOne, doc)
}
