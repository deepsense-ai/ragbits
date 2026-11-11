import type { DependentConversation } from '@ragbits/agui'

/** What the delete confirmation says about the conversations derived from the one being deleted. */
export interface DependentsCopy {
    /** The checkbox label: the question the owner answers. */
    question: string
    /** What it means to leave the box unticked. */
    ifKept: string
    /** What it means to tick it. */
    ifDeleted: string
}

/** The words for one number of dependents of one `kind`. */
interface Wording {
    /** Completes "Also delete the ...". */
    noun: string
    ifKept: string
    ifDeleted: string
}

interface KindWords {
    one: Wording
    many: Wording
}

const GENERIC: KindWords = {
    one: { noun: 'related conversation', ifKept: 'It stays available.', ifDeleted: 'It is deleted with this one.' },
    many: { noun: 'related conversations', ifKept: 'They stay available.', ifDeleted: 'They are deleted with this one.' },
}

/** The kinds core and the lib's own extensions contribute. A product words its own through
 *  `describeDependents`. */
const KIND_WORDS: Record<string, KindWords> = {
    // Conversations started from this one (ADR 0261), listed under it in the sidebar.
    child: {
        one: {
            noun: 'conversation started from this one',
            ifKept: 'It stays, listed on its own.',
            ifDeleted: 'It is deleted with this one.',
        },
        many: {
            noun: 'conversations started from this one',
            ifKept: 'They stay, listed on their own.',
            ifDeleted: 'They are deleted with this one.',
        },
    },
    report_excerpt: {
        one: {
            noun: 'report excerpt shared with reviewers',
            ifKept: 'Reviewers keep access to the excerpt.',
            ifDeleted: 'Reviewers lose access.',
        },
        many: {
            noun: 'report excerpts shared with reviewers',
            ifKept: 'Reviewers keep access to the excerpts.',
            ifDeleted: 'Reviewers lose access.',
        },
    },
}

/** The default copy: the wording of the kind when every dependent is of one known kind, the
 *  generic one otherwise (several kinds at once read as plain "related conversations"). */
export function defaultDependentsCopy(dependents: readonly DependentConversation[]): DependentsCopy {
    const kinds = new Set(dependents.map((dependent) => dependent.kind))
    const [kind] = kinds
    // Own keys only: a kind is an extension's word, and one named like an Object.prototype member
    // ("constructor") must read generically, not as that member.
    const words = kinds.size === 1 && Object.hasOwn(KIND_WORDS, kind) ? KIND_WORDS[kind] : GENERIC
    const one = dependents.length === 1
    const { noun, ifKept, ifDeleted } = one ? words.one : words.many
    return {
        question: `Also delete the ${one ? '' : `${dependents.length} `}${noun}`,
        ifKept,
        ifDeleted,
    }
}
