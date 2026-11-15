import { useEffect, useState } from 'react'
import { ShellSurface, type ShellSurfaces } from '../extension/surfaces'
import { desktopInstallCommand } from '../desktopDownload'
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
    onOpenDesktopInstall,
}: {
    username: string | null
    theme?: string
    onCycleTheme?: () => void
    onSignOut?: () => void
    accountLinksUrl?: string
    /** The desktop app for the reader's platform, set up for this server (ADR 0275). */
    desktopDownloadUrl?: string | null
    /** Opens `DesktopInstallSurface`, which the widget mounts over the whole app, not in this row. */
    onOpenDesktopInstall?: () => void
}) {
    const showDesktop = Boolean(desktopDownloadUrl && onOpenDesktopInstall)
    if (!username && !onCycleTheme && !onSignOut && !showDesktop) return null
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
            {showDesktop && (
                <button
                    type="button"
                    onClick={onOpenDesktopInstall}
                    className="agui-button"
                    data-variant="light"
                    data-icon-only
                    aria-label="Get the desktop app"
                    title="Get the desktop app — set up for this server"
                >
                    <Icon name="monitor" />
                </button>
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

/**
 * How to install the desktop app for this server. Mounted by the widget beside its other overlays,
 * not inside the account row: the row lives in the rail, and a surface there would be laid out in
 * (and clipped to) the rail's narrow column instead of over the app.
 */
export function DesktopInstallSurface({
    shell,
    open,
    onClose,
    desktopDownloadUrl,
}: {
    shell: ShellSurfaces
    open: boolean
    onClose: () => void
    desktopDownloadUrl: string
}) {
    const [copyStatus, setCopyStatus] = useState('')
    const command = desktopInstallCommand(desktopDownloadUrl)
    useEffect(() => {
        if (open) setCopyStatus('')
    }, [open])
    return (
        <ShellSurface shell={shell} kind="modal" id="desktop.install"
            open={open} onClose={onClose} title="Install the desktop client">
            {command ? <div className="space-y-4">
                <p>Open Terminal and run this command to install or update the desktop client:</p>
                <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded-md bg-surface p-3 text-sm"><code>{command}</code></pre>
                <button type="button" className="agui-button" onClick={async () => {
                    try { await navigator.clipboard.writeText(command); setCopyStatus('Copied') }
                    catch { setCopyStatus('Select and copy the command above.') }
                }}>Copy command</button>
                <p role="status">{copyStatus}</p>
                <p>Your saved settings and sign-in are kept. Quit the client before updating, then run <code>~/.local/bin/ragbits-desktop</code>.</p>
            </div> : <div className="space-y-4">
                <p>Download and extract the Windows app, then run <code>ragbits-desktop.exe</code>. Quit an existing client before replacing it; your saved settings are kept.</p>
                <a href={desktopDownloadUrl} download className="agui-button">Download for Windows</a>
            </div>}
        </ShellSurface>
    )
}
