/**
 * What a project reports about one of its users: the shapes the Access lists read (ADR 0222).
 * `usage: null` means *unknown*, and must never render as zero; `in_directory: false` marks someone
 * analytics saw but no directory holds, visible because they are spending and not editable because
 * there is no row to write.
 */

export interface UsageBucket {
    start: string
    turns: number
    total_tokens: number
}

/** One user's usage, as `ragbits_analytics.users` folds it. Every measure covers every turn the scan
 *  saw; only `window_*` and `buckets` are windowed. */
export interface UserUsage {
    conversations_owned: number
    conversations_written: number
    agents: string[]
    turns: number
    failed_turns: number
    messages: number
    tool_calls: number
    input_tokens: number
    output_tokens: number
    cached_tokens: number
    total_tokens: number
    priced_calls: number
    unpriced_calls: number
    cost_usd: number | null
    first_activity_at: string | null
    last_activity_at: string | null
    window_turns: number
    window_total_tokens: number
    buckets: UsageBucket[]
}

export interface AccessUser {
    user_id: string
    email?: string | null
    name?: string | null
    provider?: string | null
    roles: string[]
    disabled: boolean
    /** False when analytics saw them but the directory has no row — usage without manageable access. */
    in_directory?: boolean
    /** True while this is a grant an operator pre-created and nobody has signed in against yet. */
    pending?: boolean
    /** True when the project's instances disagreed about this user's access. */
    divergent?: boolean
    usage?: UserUsage | null
}

/** The roles a project offers. An older project declares none: `admin` has always existed. */
export function rolesOrDefault(declared: string[] | undefined): string[] {
    return declared?.length ? declared : ['admin']
}

/** Mirrors `ragbits_auth.credentials.EMAIL_PATTERN`: what a project accepts as a login. */
export const EMAIL_PATTERN = /^[a-z0-9._+-]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$/
