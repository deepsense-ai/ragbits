/**
 * The Users tab's read model and every decision it makes — pure, so the parts that are easy to get
 * quietly wrong (validation, the create body, the arithmetic the UI warns about) are testable
 * without a DOM or a server.
 *
 * The shapes mirror the launcher's own console-user API (`/api/users`, ADR 0067). One rule
 * drives the create body: the console user and any project grants are **two identities sharing an
 * address**, provisioned in one form and never linked — the project half is relayed verbatim to
 * each project's `POST /api/auth/admin/users`, where ADR 0048's pending grant is claimed at the
 * person's first verified sign-in.
 */
import { EMAIL_PATTERN } from '../access/accessState'
import {
    allows as holds,
    effectivePermissions,
    type Override,
    type Permissions,
    type Role,
} from '../permissions'

/**
 * A role id. Open, not a union: roles are rows an operator builds (`/api/roles`), and a
 * closed set here would be the very thing this change removed from the launcher.
 */
export type ConsoleRole = string

export interface ConsoleAccount {
    subject: string
    display_name: string
    role: ConsoleRole
    /** Per-person exceptions on top of the role — see `../permissions`. */
    overrides?: Override[]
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

export interface UsersListing {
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
    /** `developer` for the developer sign-in (ADR 0159), which opens the launcher's own page
     *  rather than redirecting to an issuer. */
    kind?: 'oidc' | 'developer'
}

/**
 * Why a redirect sign-in bounced back, keyed by the `?signin=` the launcher redirects with.
 *
 * The launcher never puts the address in the query — that lands in browser history — so these say
 * what happened without saying who to.
 */
export const SIGNIN_REFUSALS: Record<string, string> = {
    untrusted_token:
        'The sign-in provider returned an identity this launcher could not verify. Ask an administrator to check the launcher log.',
    no_account:
        'No console account holds that address. An administrator has to create it first — signing in never creates one.',
    unverified: 'That sign-in did not confirm the email address, so it cannot be matched to an account.',
    disabled: 'That account is disabled.',
    issuer_refused: 'The sign-in provider refused, or you cancelled.',
    expired: 'That sign-in took too long — start it again.',
    exchange_failed:
        'The sign-in provider could not be reached, or returned an unusable identity — the launcher log has the details.',
    malformed: 'That sign-in came back malformed — start it again.',
    application_refused:
        'The application did not admit this account. Ask an administrator for access.',
    unavailable: 'This launcher could not read its accounts. Try again shortly.',
    ambiguous:
        'That sign-in is linked to one account but its email address belongs to another. An administrator has to sort out which is right before you can sign in.',
}

/** What `GET /api/session` answers — the sign-in gate's whole input. */
export interface SessionInfo {
    setup?: boolean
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
    /** What this session may actually do — the gate answers off these, so the console offers off
     *  them too. A role id alone would be wrong for anyone holding an override. */
    permissions?: Permissions
    must_change_password?: boolean
}

/** Mirrors the launcher's bound (`admin_accounts::MIN_PASSWORD_LENGTH`). */
export const MIN_PASSWORD_LENGTH = 12

// Re-exported so the shell asks one module what it may offer. Both answer `false` for an unknown
// set — the poll cycle before `/me` lands, or the edge path — so the console offers nothing rather
// than flashing controls at somebody for a second. The launcher enforces either way; this only
// decides what is offered.
export { allows, allowsAnywhere } from '../permissions'

/**
 * How a project can take a person the console provisions into it — a fact about that project, read
 * from its own directory, not a choice the operator makes.
 *
 * `password` — it serves the local credentials provider, so the console writes a **complete
 * account**: address, secret and roles, usable the moment it returns.
 * `redirect` — it signs people in through an issuer only, so the console writes a **pending grant**
 * claimed at that person's first verified sign-in (ADR 0048).
 * `none` — it serves no sign-in at all; there is nothing to write and nothing that would ever claim
 * a grant.
 */
export type GrantShape = 'password' | 'redirect' | 'none'

/** The local credentials provider's name on the project side. */
export const PASSWORD_PROVIDER = 'password'

/**
 * Which shape a project takes, from the providers it serves.
 *
 * A project that serves *both* takes the password shape: it gives the person something they can use
 * today, and — because the login is their email address — a later verified sign-in through the
 * issuer resolves to that same account rather than a second one (ADR 0069). Preferring the grant
 * there would hand them an invitation they cannot act on until SSO is set up for them.
 */
export function grantShape(providers: string[] | undefined): GrantShape {
    const served = providers ?? []
    if (served.includes(PASSWORD_PROVIDER)) return 'password'
    return served.length ? 'redirect' : 'none'
}

/** What the console knows about one project once it has read that project's directory. */
export interface ProjectDirectory {
    providers: string[]
    roles: string[]
}

/** One project grant riding the create form. */
export interface GrantDraft {
    enabled: boolean
    /** Which redirect provider claims the grant. Unused, and not asked for, on a password project. */
    provider: string
    /** The roles ticked from the ones this project declares. */
    roles: string[]
}

export interface NewUserDraft {
    subject: string
    displayName: string
    role: ConsoleRole
    /** The console password. Optional: an account with none signs in through any configured
     *  provider that verifies its address (ADR 0069). */
    password: string
    mustChangePassword: boolean
    /** The marker: whether this person also works inside projects. Off, and the account is for this
     *  console alone. */
    intoProjects: boolean
    /** One initial password, used for every ticked project that takes a local account. Each project
     *  hashes its own copy and forces a change at that project's first sign-in, so the shared value
     *  is an opening move rather than a standing credential. */
    projectPassword: string
    grants: Record<string, GrantDraft>
    /** Each ticked project's directory, once read. Absent means "not read yet". */
    directories: Record<string, ProjectDirectory>
}

export const emptyUserDraft = (role: ConsoleRole): NewUserDraft => ({
    subject: '',
    displayName: '',
    role,
    password: '',
    mustChangePassword: true,
    intoProjects: false,
    projectPassword: '',
    grants: {},
    directories: {},
})

export interface UserDraftErrors {
    subject?: string
    password?: string
    projectPassword?: string
}

/** The launcher re-validates everything; this exists so the form can refuse before a round trip. */
export function validateNewUser(draft: NewUserDraft): UserDraftErrors {
    const errors: UserDraftErrors = {}
    const subject = draft.subject.trim().toLowerCase()
    if (!subject) errors.subject = 'A subject is required — usually an email address.'
    else if (/\s/.test(subject)) errors.subject = 'A subject cannot contain spaces.'
    else if (subject === 'local-admin') errors.subject = 'That name is the loopback bootstrap principal.'
    // A password is optional: an account with none signs in through any configured provider that
    // verifies its address (ADR 0069). A typed one must meet the launcher's floor.
    if (draft.password && draft.password.length < MIN_PASSWORD_LENGTH)
        errors.password = `At least ${MIN_PASSWORD_LENGTH} characters.`
    // A project's local account signs in with an email *address* and the project enforces that
    // (`ragbits_auth.credentials.validate_username`). A console subject need only be an address-like
    // string, so `mgr@corp` is a valid console subject and a 422 from every project it is sent to
    // — reported per project, after the console account had already been created. Named here, at
    // the field, while it can still be fixed.
    if (!errors.subject && subject && needsProjectPassword(draft) && !EMAIL_PATTERN.test(subject))
        errors.subject = 'A project account signs in with a full email address, e.g. ada@example.com.'
    // Required only when some ticked project takes a local account. A draft that only invites
    // people through their issuer has no secret to set, and demanding one would be asking for a
    // password nothing will ever check.
    if (needsProjectPassword(draft) && draft.projectPassword.length < MIN_PASSWORD_LENGTH)
        errors.projectPassword = draft.projectPassword
            ? `At least ${MIN_PASSWORD_LENGTH} characters.`
            : 'An initial password is required for a project that signs people in with one.'
    return errors
}

/** The projects this draft would provision into — ticked, and only while the marker is on. */
export function tickedProjects(draft: NewUserDraft): [string, GrantDraft][] {
    if (!draft.intoProjects) return []
    return Object.entries(draft.grants).filter(([, grant]) => grant.enabled)
}

/** The shape a ticked project takes, or `none` while its directory is still being read. */
export const shapeOf = (draft: NewUserDraft, project: string): GrantShape =>
    grantShape(draft.directories[project]?.providers)

/**
 * The `POST /api/users` body for a draft — the console account, and one entry per project.
 *
 * The two project shapes are genuinely different acts and the body says so, which is why this is
 * not one relayed shape with optional fields:
 *
 * - a **password** project gets `username` and `password`: a complete account, usable the moment
 *   the create returns, with `must_change_password` so the person replaces the operator's opening
 *   value at that project's first sign-in.
 * - a **redirect** project gets `email` and `name` under the chosen provider: a pending row claimed
 *   at first verified sign-in (ADR 0048).
 *
 * The address is the same either way, which is what makes them one person: a later verified sign-in
 * through any issuer resolves to the account the password created (ADR 0069).
 */
export function createUserBody(draft: NewUserDraft): Record<string, unknown> {
    const subject = draft.subject.trim().toLowerCase()
    const displayName = draft.displayName.trim() || subject
    const projects = tickedProjects(draft)
        .map(([project, grant]) => ({ project, grant, shape: shapeOf(draft, project) }))
        // A project whose directory is unread, or which serves no sign-in at all, is dropped rather
        // than sent: the launcher would relay it and the project would refuse it, one 422 at a time.
        .filter(({ grant, shape }) => shape === 'password' || (shape === 'redirect' && grant.provider))
        .map(({ project, grant, shape }) => ({
            project,
            user: shape === 'password'
                ? {
                    provider: PASSWORD_PROVIDER,
                    username: subject,
                    password: draft.projectPassword,
                    must_change_password: true,
                    roles: grant.roles,
                }
                : {
                    provider: grant.provider,
                    email: subject,
                    name: displayName,
                    roles: grant.roles,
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

/** Whether any ticked project takes a local account — which is what makes the initial project
 *  password required rather than optional. */
export function needsProjectPassword(draft: NewUserDraft): boolean {
    return tickedProjects(draft).some(([project]) => shapeOf(draft, project) === 'password')
}

/**
 * Whether a ticked project cannot be submitted as it stands — a redirect project with no provider
 * chosen, or one that serves no sign-in at all.
 *
 * The submit blocks on it, because the old behaviour silently dropped such grants from the request
 * and reported success without them.
 */
export function hasProviderlessGrant(draft: NewUserDraft): boolean {
    return tickedProjects(draft).some(([project, grant]) => {
        const shape = shapeOf(draft, project)
        return shape === 'none' || (shape === 'redirect' && !grant.provider)
    })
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
 * Whether `account` matches a free-text search — subject, display name, the role's id *and* its
 * shown name, and the permissions any override names.
 *
 * The role is matched by both spellings because an operator reading the table sees "Log reader"
 * and an operator reading the API sees `log-reader`, and a search that only knew one of them
 * would come up empty for whichever half the person happened to type.
 */
export function matchesUser(account: ConsoleAccount, query: string, roles: Role[]): boolean {
    const needle = query.trim().toLowerCase()
    if (!needle) return true
    const role = roles.find((candidate) => candidate.id === account.role)
    return [
        account.subject,
        account.display_name,
        account.role,
        role?.display_name ?? '',
        ...(account.identities ?? []),
        ...(account.overrides ?? []).map((entry) => entry.permission),
    ].some((field) => field.toLowerCase().includes(needle))
}

/** Whether one console user can govern the launcher: hold, launcher-wide, every governing
 *  permission, once their role and their live overrides are resolved together. */
export function accountCanGovern(
    account: ConsoleAccount,
    roles: Role[],
    governing: string[],
    now: Date,
): boolean {
    if (account.disabled) return false
    const role = roles.find((candidate) => candidate.id === account.role)
    const resolved = effectivePermissions(role, account.overrides ?? [], now)
    // Launcher-wide, and asked of the resolved set rather than the role's grants: a deny cancels
    // the governing permission it names, and an expired allow never counted in the first place.
    return governing.every((permission) => holds(resolved, permission, null))
}

/**
 * Whether removing, demoting or disabling `subject` would leave nobody able to manage this
 * launcher's console users and roles — the launcher refuses that with a 409, and the UI disables
 * the control and says why instead of surfacing the refusal after the click.
 *
 * The successor to "the last enabled admin". It has to resolve roles and overrides rather than
 * compare a role name, because with configurable roles two people on one role can hold different
 * permissions, and a role named `admin` need not govern anything.
 */
export function isLastGoverningUser(
    admins: ConsoleAccount[],
    subject: string,
    roles: Role[],
    governing: string[],
    now: Date = new Date(),
): boolean {
    const target = admins.find((account) => account.subject === subject)
    if (!target || !accountCanGovern(target, roles, governing, now)) return false
    return !admins.some(
        (account) =>
            account.subject !== subject && accountCanGovern(account, roles, governing, now),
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
