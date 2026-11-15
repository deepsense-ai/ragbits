/**
 * The desktop app's download (ADR 0275): the account row links to the app for the reader's own
 * platform, where the server's desktop channel offers one.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { useState } from 'react'
import { AccountRow, DesktopInstallSurface } from '../src/components/AccountRow'
import { ShellSurfaces } from '../src/extension/surfaces'
import { desktopDownloadUrl, desktopInstallCommand, readerPlatform } from '../src/desktopDownload'

afterEach(cleanup)

/** The row's button and the surface the widget mounts beside its other overlays. */
function Desktop({ url }: { url: string }) {
    const [shell] = useState(() => new ShellSurfaces())
    const [open, setOpen] = useState(false)
    return (
        <>
            <AccountRow username={null} desktopDownloadUrl={url} onOpenDesktopInstall={() => setOpen(true)} />
            <DesktopInstallSurface shell={shell} open={open} onClose={() => setOpen(false)} desktopDownloadUrl={url} />
        </>
    )
}

describe('the reader platform', () => {
    it.each([
        [{ userAgentData: { platform: 'Windows', mobile: false } }, 'windows'],
        [{ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5)', platform: 'MacIntel' }, 'macos'],
        [{ userAgent: 'Mozilla/5.0 (X11; Linux x86_64)', platform: 'Linux x86_64' }, 'linux'],
        [{ userAgent: 'Mozilla/5.0 (Linux; Android 14; Pixel 8)', platform: 'Linux armv8l' }, null],
        [{ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)', platform: 'iPhone' }, null],
        [{ userAgentData: { platform: 'Android', mobile: true } }, null],
    ] as const)('reads %j as %s', (nav, expected) => {
        expect(readerPlatform(nav)).toBe(expected)
    })
})

describe('the download link', () => {
    const features = { desktop: { downloads: ['linux', 'windows'] } }

    it('points at the server\'s zip for an offered platform', () => {
        expect(desktopDownloadUrl(features, 'https://desk.example/travel/', 'linux')).toBe(
            'https://desk.example/travel/api/desktop/download/linux',
        )
    })

    it('prefers an endpoint-prefilled installer when the server offers one', () => {
        expect(desktopDownloadUrl({ desktop: { downloads: ['linux'], installers: ['linux'] } }, '', 'linux')).toBe(
            '/api/desktop/install/linux',
        )
    })

    it.each([
        ['a platform the server does not offer', features, 'macos'],
        ['a reader on no desktop', features, null],
        ['a server without the desktop channel', {}, 'linux'],
        ['a malformed payload', { desktop: { downloads: 'linux' } }, 'linux'],
    ] as const)('is absent for %s', (_, given, platform) => {
        expect(desktopDownloadUrl(given, '', platform)).toBeNull()
    })

    it('shows in the account row on its own', () => {
        render(<Desktop url="/api/desktop/download/linux" />)
        fireEvent.click(screen.getByRole('button', { name: 'Get the desktop app' }))
        expect(screen.getByRole('dialog')).toHaveTextContent('curl -fsSL')
        expect(screen.getByRole('dialog')).toHaveTextContent('/api/desktop/install/linux.sh')
        expect(screen.queryByRole('link', { name: 'Get the desktop app' })).toBeNull()
    })
})

it('keeps proxy prefixes in absolute commands', () => {
    expect(desktopInstallCommand("https://desk.example/travel/api/desktop/download/macos"))
        .toBe("curl -fsSL 'https://desk.example/travel/api/desktop/install/macos.sh' | bash")
    expect(desktopInstallCommand('/api/desktop/download/windows')).toBeNull()
})

it('shows Windows download instructions in a modal', () => {
    render(<Desktop url="/api/desktop/download/windows" />)
    fireEvent.click(screen.getByRole('button', { name: 'Get the desktop app' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('ragbits-desktop.exe')
    expect(screen.getByRole('link', { name: 'Download for Windows' })).toHaveAttribute('href', '/api/desktop/download/windows')
})

it('opens install instructions for the existing Linux run installer link', () => {
    render(<Desktop url="/atsu/api/desktop/install/linux" />)
    fireEvent.click(screen.getByRole('button', { name: 'Get the desktop app' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('/atsu/api/desktop/install/linux.sh')
    expect(screen.getByRole('dialog')).toHaveTextContent('curl -fsSL')
})
