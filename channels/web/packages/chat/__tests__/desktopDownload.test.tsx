/**
 * The desktop app's download (ADR 0275): the account row links to the app for the reader's own
 * platform, where the server's desktop channel offers one.
 */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { AccountRow } from '../src/components/AccountRow'
import { desktopDownloadUrl, readerPlatform } from '../src/desktopDownload'

afterEach(cleanup)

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
        render(<AccountRow username={null} desktopDownloadUrl="/api/desktop/download/linux" />)
        expect(screen.getByRole('link', { name: 'Get the desktop app' })).toHaveAttribute(
            'href',
            '/api/desktop/download/linux',
        )
    })
})
