/**
 * The Administrators tab's read model and every decision it makes — pure, so the parts that are
 * easy to get quietly wrong (validation, the create body, the last-admin arithmetic the UI warns
 * about) are testable without a DOM or a server.
 *
 * The shapes mirror the launcher's own console-account API (`/ragbits/api/admins`, proposed ADR
 * 0054). One rule drives the create body: the launcher account and any project grants are **two
 * identities sharing an address**, provisioned in one form and never linked — the project half is
 * relayed verbatim to each project's `POST /api/auth/admin/users`, where ADR 0048's pending grant
 * is claimed at the person's first verified sign-in.
 */

export type ConsoleRole = 'admin' | 'manager' | 'viewer'

/** Ordered by privilege, the way the launcher compares them. */
export const CONSOLE_ROLES: ConsoleRole[] = ['viewer', 'manager', 'admin']

export const ROLE_HELP: Record<ConsoleRole, string> = {
    viewer: 'Read the console: overview, analytics, project users, logs.',
    manager: 'Also operate: start and stop projects, manage project users.',
    admin: 'Also govern: register and delete projects, manage administrators.',
}

export interface ConsoleAccount {
    subject: string
    display_name: string
    role: ConsoleRole
    /** Whether a password credential exists — sent beside the account by `list_admins`, so the
     *  listing never implies a password sign-in an account does not have. */
    has_password?: boolean
    /** The redirect providers that have linked to this account so far (ADR 0069). Informational:
     *  any provider that verifies the address can sign this account in, listed or not. */
    identities?: string[]
    disabled: boolean
    created_at: string
    updated_at: string
}

export interface AdminsListing {
    admins: ConsoleAccount[]
    /** True while some account still carries the launcher-seeded `admin`/`admin` password. */
    default_password_stands: boolean
}

/** One redirect sign-in provider the launcher runs itself — a button on the sign-in screen. */
export interface SignInProvider {
    name: string
    display_name: string
    /** False when an operator declared the provider but left `issuer` or `client_id` blank. */
    configured: boolean
    /** Which field is missing, when it is not configured. */
    missing: string | null
}

/**
 * Why a redirect sign-in bounced back, keyed by the `?signin=` the launcher redirects with.
 *
 * The launcher never puts the address in the query — that lands in browser history — so these say
 * what happened without saying who to.
 */
export const SIGNIN_REFUSALS: Record<string, string> = {
    no_account:
        'No console account holds that address. An administrator has to create it first — signing in never creates one.',
    unverified: 'That sign-in did not confirm the email address, so it cannot be matched to an account.',
    disabled: 'That account is disabled.',
    issuer_refused: 'The sign-in provider refused, or you cancelled.',
    expired: 'That sign-in took too long — start it again.',
    exchange_failed:
        'The sign-in provider could not be reached, or returned an unusable identity — the launcher log has the details.',
    malformed: 'That sign-in came back malformed — start it again.',
    unavailable: 'This launcher could not read its accounts. Try again shortly.',
    ambiguous:
        'That sign-in is linked to one account but its email address belongs to another. An administrator has to sort out which is right before you can sign in.',
    untrusted_token:
        'The sign-in provider returned an identity this launcher could not accept — either it did not verify against the provider\'s published keys, or the address it claimed is not usable. Nothing is wrong with your account; the launcher log names the check that failed.',
}

/** What `GET /ragbits/api/session` answers — the sign-in gate's whole input. */
export interface SessionInfo {
    authenticated: boolean
    /** Whether a subject/password form is offered. */
    password_login: boolean
    /** Redirect providers (Cognito, Google, a corporate issuer): one button each, rendered off
     *  this list rather than off a flag, so the screen cannot offer what the launcher won't serve. */
    providers: SignInProvider[]
    /** Whether an authenticating edge is configured — the honest explanation when neither a form
     *  nor a button is on offer. */
    edge_configured: boolean
    subject?: string
    display_name?: string
    role?: ConsoleRole
    must_change_password?: boolean
}

/** Mirrors the launcher's bound (`admin_accounts::MIN_PASSWORD_LENGTH`). */
export const MIN_PASSWORD_LENGTH = 12

// Both name the roles that *may*, rather than the ones that may not: an unknown role — the poll
// cycle before `/me` lands on the edge path — then offers nothing, instead of flashing Start/Stop
// at a viewer for a second. The server enforces either way; this only decides what is offered.
export const canOperate = (role: ConsoleRole | undefined): boolean =>
    role === 'manager' || role === 'admin'
export const canGovern = (role: ConsoleRole | undefined): boolean => role === 'admin'

/** One project grant riding the create form: which sign-in provider claims it, with which roles. */
export interface GrantDraft {
    enabled: boolean
    provider: string
    /** Raw as typed — parsed only at submit, because splitting on every keystroke made the comma
     *  untypable (the field's value re-rendered without it before the next character landed). */
    rolesText: string
}

export interface NewAdminDraft {
    subject: string
    displayName: string
    role: ConsoleRole
    password: string
    mustChangePassword: boolean
    grants: Record<string, GrantDraft>
}

export const emptyAdminDraft = (): NewAdminDraft => ({
    subject: '',
    displayName: '',
    role: 'viewer',
    password: '',
    mustChangePassword: true,
    grants: {},
})

export interface AdminDraftErrors {
    subject?: string
    password?: string
}

/** The launcher re-validates everything; this exists so the form can refuse before a round trip. */
export function validateNewAdmin(draft: NewAdminDraft): AdminDraftErrors {
    const errors: AdminDraftErrors = {}
    const subject = draft.subject.trim().toLowerCase()
    if (!subject) errors.subject = 'A subject is required — usually an email address.'
    else if (/\s/.test(subject)) errors.subject = 'A subject cannot contain spaces.'
    else if (subject === 'local-admin') errors.subject = 'That name is the loopback bootstrap principal.'
    // A password is optional: an account with none signs in through any configured provider that
    // verifies its address (ADR 0069). A typed one must meet the launcher's floor.
    if (draft.password && draft.password.length < MIN_PASSWORD_LENGTH)
        errors.password = `At least ${MIN_PASSWORD_LENGTH} characters.`
    return errors
}

/**
 * The `POST /ragbits/api/admins` body for a draft. The grant half sends the *address* under the
 * chosen provider — a pending row claimed at first verified sign-in — so only redirect providers
 * belong here; a project's local `password` accounts are a different identity with its own
 * username and are created from the project's Access tab instead.
 */
export function createAdminBody(draft: NewAdminDraft): Record<string, unknown> {
    const subject = draft.subject.trim().toLowerCase()
    const displayName = draft.displayName.trim() || subject
    const projects = Object.entries(draft.grants)
        .filter(([, grant]) => grant.enabled && grant.provider)
        .map(([project, grant]) => ({
            project,
            user: {
                provider: grant.provider,
                email: subject,
                name: displayName,
                roles: grant.rolesText.split(',').map((role) => role.trim()).filter(Boolean),
            },
        }))
    return {
        subject,
        display_name: displayName,
        role: draft.role,
        ...(draft.password ? { password: draft.password, must_change_password: draft.mustChangePassword } : {}),
        ...(projects.length ? { projects } : {}),
    }
}

/** Whether any ticked project still lacks a provider — the submit blocks on it, because the old
 *  behaviour silently dropped such grants from the request and reported success without them. */
export function hasProviderlessGrant(draft: NewAdminDraft): boolean {
    return Object.values(draft.grants).some((grant) => grant.enabled && !grant.provider)
}

/** Per-project outcome of a create, as the launcher reports it. */
export interface GrantOutcome {
    project: string
    status: number
    instance?: string
    detail?: string | null
}

export const grantSucceeded = (outcome: GrantOutcome): boolean => outcome.status >= 200 && outcome.status < 300

/**
 * Whether removing or demoting `subject` would leave no enabled admin — the launcher refuses this
 * with a 409; the UI disables the control and says why instead of surfacing the refusal.
 */
export function isLastEnabledAdmin(admins: ConsoleAccount[], subject: string): boolean {
    const target = admins.find((account) => account.subject === subject)
    if (!target || target.role !== 'admin' || target.disabled) return false
    return !admins.some(
        (account) => account.subject !== subject && account.role === 'admin' && !account.disabled,
    )
}

/** The listing with one account's fields updated in place.
 *
 * A merge, not a replace: the PATCH response is the bare account — `has_password` is injected
 * only by the listing, and empty `identities` is skipped by serde — so replacing the row wholesale
 * flipped a password-holder's chip to "none yet" until a manual refresh. */
export function withAccount(admins: ConsoleAccount[], updated: ConsoleAccount): ConsoleAccount[] {
    return admins.map((account) =>
        account.subject === updated.subject ? { ...account, ...updated } : account
    )
}
