/**
 * The desktop app's download (ADR 0275): where the server runs the desktop channel and offers the
 * app for the reader's own platform, the account row opens installation instructions for it — an app with settings
 * that name this server, so the person starts it and signs in.
 *
 * The platforms offered are public in `/api/config`'s `features.desktop.downloads`; the zip is
 * `<api root>/api/desktop/download/<platform>`.
 */

export type DesktopPlatform = 'linux' | 'macos' | 'windows'

const PLATFORMS: readonly DesktopPlatform[] = ['linux', 'macos', 'windows']

interface NavigatorLike {
    userAgent?: string
    platform?: string
    userAgentData?: { platform?: string; mobile?: boolean }
}

/** The desktop platform this browser runs on, or `null` — a phone, a tablet, ChromeOS, or a
 *  platform the app is not built for. */
export function readerPlatform(nav: NavigatorLike | undefined = globalThis.navigator): DesktopPlatform | null {
    if (!nav) return null
    if (nav.userAgentData?.mobile) return null
    const ua = nav.userAgent ?? ''
    if (/Android|iPhone|iPad|iPod|CrOS/i.test(ua)) return null
    const hint = `${nav.userAgentData?.platform ?? ''} ${nav.platform ?? ''} ${ua}`
    if (/Win/i.test(hint)) return 'windows'
    if (/Mac/i.test(hint)) return 'macos'
    if (/Linux|X11/i.test(hint)) return 'linux'
    return null
}

/** The download link for `platform`, or `null` where the server offers none for it. */
export function desktopDownloadUrl(
    features: Record<string, unknown>,
    apiRoot: string,
    platform: DesktopPlatform | null,
): string | null {
    if (!platform) return null
    const desktop = features.desktop
    if (typeof desktop !== 'object' || desktop === null) return null
    const offered = (desktop as { downloads?: unknown }).downloads
    if (!Array.isArray(offered) || !offered.includes(platform) || !PLATFORMS.includes(platform)) return null
    const installers = (desktop as { installers?: unknown }).installers
    const route = Array.isArray(installers) && installers.includes(platform) ? 'install' : 'download'
    return `${apiRoot.replace(/\/$/, '')}/api/desktop/${route}/${platform}`
}

/** A shell-quoted, absolute URL, including the agent's reverse-proxy prefix. */
export function desktopInstallCommand(downloadUrl: string): string | null {
    if (!/\/(?:download|install)\/(linux|macos)$/.test(downloadUrl)) return null
    const url = new URL(downloadUrl.replace(/\/(?:download|install)\/(linux|macos)$/, '/install/$1.sh'), window.location.href)
    const quoted = "'" + url.href.replace(/'/g, "'\"'\"'") + "'"
    return `curl -fsSL ${quoted} | bash`
}
