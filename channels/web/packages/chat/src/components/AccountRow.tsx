import { Icon } from '@ragbits/agui-react'

/** Up to two letters for the avatar, from an address's local part (`jan.kowalski@…` → `JK`). */
export function initials(username: string): string {
    const local = username.split('@')[0] ?? ''
    const parts = local.split(/[._\-\s]+/).filter(Boolean)
    const letters = parts.length > 1 ? parts[0][0] + parts[1][0] : local.slice(0, 2)
    return letters.toUpperCase()
}

/**
 * The session's own controls in one row: who is signed in, the theme cycle and sign-out. It
 * closes the rail (its foot) and, where there is no rail, the header's overflow menu — the page
 * and the session, not the conversation, so it stays out of the conversation's header (ADR 0230).
 * Collapsed, the row stands on end so it fits the rail's icon strip.
 */
export function AccountRow({
    username,
    theme,
    onCycleTheme,
    onSignOut,
    accountLinksUrl,
    desktopDownloadUrl,
}: {
    username: string | null
    theme?: string
    onCycleTheme?: () => void
    onSignOut?: () => void
    accountLinksUrl?: string
    /** The desktop app for the reader's platform, set up for this server (ADR 0275). */
    desktopDownloadUrl?: string | null
}) {
    if (!username && !onCycleTheme && !onSignOut && !desktopDownloadUrl) return null
    return (
        <div className="agui-account" data-testid="account-row">
            {username && (
                <>
                    <span className="agui-account-avatar" title={username} aria-hidden>
                        {initials(username)}
                    </span>
                    <span
                        className="agui-account-name"
                        title={username}
                        aria-label={`Signed in as ${username}`}
                    >
                        {username}
                    </span>
                </>
            )}
            {onCycleTheme && (
                <button
                    type="button"
                    onClick={onCycleTheme}
                    aria-label={`Cycle theme (current: ${theme})`}
                    // The cycle runs through however many themes the server offers, so the glyph
                    // names the control rather than the next state.
                    title={`Theme: ${theme}`}
                    className="agui-button"
                    data-variant="light"
                    data-icon-only
                >
                    <Icon name="contrast" />
                </button>
            )}
            {desktopDownloadUrl && (
                <a
                    href={desktopDownloadUrl}
                    download
                    className="agui-button"
                    data-variant="light"
                    data-icon-only
                    aria-label="Get the desktop app"
                    title="Get the desktop app — set up for this server"
                >
                    <Icon name="monitor" />
                </a>
            )}
            {accountLinksUrl && <a href={accountLinksUrl} className="agui-button" data-variant="light" data-icon-only aria-label="Sign-in methods" title="Sign-in methods"><Icon name="settings" /></a>}
            {onSignOut && (
                <button
                    type="button"
                    onClick={onSignOut}
                    aria-label="Sign out"
                    title="Sign out"
                    className="agui-button"
                    data-variant="light"
                    data-icon-only
                >
                    <Icon name="log-out" />
                </button>
            )}
        </div>
    )
}
