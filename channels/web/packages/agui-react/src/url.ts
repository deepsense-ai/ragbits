/**
 * URL safety for agent-controlled link targets rendered as `href`s in the timeline.
 *
 * Reference/source/artifact URLs come from the agent (a `ragbits.reference` event, a subagent's
 * `detail.sources`, a `ragbits.artifact`), and React does not reliably block a `javascript:` href —
 * so via conversation sharing one user's prompt-injected URL could become another user's
 * click-to-run script. `safeHref` mirrors the href policy DOMPurify already enforces on the markdown
 * path: http/https/mailto and relative URLs pass; everything else (javascript:, data:, vbscript:, …)
 * is refused so the caller renders plain text instead of a link.
 */

const ALLOWED_SCHEMES = new Set(['http:', 'https:', 'mailto:'])

// Resolving against a base means a relative URL (`/blobs/x`, `#frag`) inherits the base's https
// scheme and passes, while an absolute URL keeps its own scheme for the check. The URL parser also
// normalizes control-char dodges (`java\tscript:` -> `javascript:`), so they can't slip through.
const RESOLUTION_BASE = 'https://ragbits.invalid/'

/**
 * The URL to use as an `href`, or `null` if it isn't a safe link target. Returns the *original*
 * string (relative URLs stay relative) — resolution against the base is only used to read the scheme.
 */
export function safeHref(raw: string | null | undefined): string | null {
    const url = raw?.trim()
    if (!url) return null
    let protocol: string
    try {
        protocol = new URL(url, RESOLUTION_BASE).protocol
    } catch {
        return null
    }
    return ALLOWED_SCHEMES.has(protocol) ? url : null
}

/**
 * A compact, spoof-resistant label for a link whose visible text would otherwise be the raw URL:
 * the hostname for an absolute http(s) URL, else the original text (relative URLs have no host).
 */
export function hostnameLabel(raw: string): string {
    try {
        return new URL(raw).hostname || raw
    } catch {
        return raw
    }
}
