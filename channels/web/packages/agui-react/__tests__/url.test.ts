import { describe, expect, it } from 'vitest'
import { hostnameLabel, safeHref } from '../src/url'

describe('safeHref allows only safe link schemes for agent-controlled URLs', () => {
    it('passes http/https/mailto and relative URLs verbatim', () => {
        expect(safeHref('https://example.com/x')).toBe('https://example.com/x')
        expect(safeHref('http://example.com')).toBe('http://example.com')
        expect(safeHref('mailto:a@b.com')).toBe('mailto:a@b.com')
        expect(safeHref('/blobs/abc')).toBe('/blobs/abc') // relative stays relative
        expect(safeHref('#section')).toBe('#section')
    })

    it('refuses javascript:, data:, vbscript:, and control-char dodges', () => {
        expect(safeHref('javascript:alert(1)')).toBeNull()
        expect(safeHref('  javascript:alert(1)')).toBeNull() // leading whitespace
        expect(safeHref('JavaScript:alert(1)')).toBeNull() // case
        expect(safeHref('java\tscript:alert(1)')).toBeNull() // control-char split
        expect(safeHref('data:text/html,<script>alert(1)</script>')).toBeNull()
        expect(safeHref('vbscript:msgbox(1)')).toBeNull()
        expect(safeHref('')).toBeNull()
        expect(safeHref(null)).toBeNull()
        expect(safeHref(undefined)).toBeNull()
    })
})

describe('hostnameLabel', () => {
    it('returns the hostname of an absolute URL and the raw text otherwise', () => {
        expect(hostnameLabel('https://docs.example.com/a/b?q=1')).toBe('docs.example.com')
        expect(hostnameLabel('/relative/path')).toBe('/relative/path')
        expect(hostnameLabel('not a url')).toBe('not a url')
    })
})
