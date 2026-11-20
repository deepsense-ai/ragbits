/**
 * UI icons — the glyphs on chrome controls (header actions, sidebar row actions,
 * plugin buttons), as opposed to `timeline/icons.tsx`, whose set names AG-UI event
 * categories.
 *
 * Inline SVG paths rather than an icon package: this library is embedded into host
 * pages, and neither a runtime fetch (iconify) nor a multi-hundred-kilobyte sprite
 * is a reasonable thing to impose on one. A dozen 24×24 stroke paths cost nothing
 * and tree-shake with the component that names them.
 *
 * Sizing and color come from CSS — the svg is `1em` square and `currentColor`, so
 * `.agui-button .agui-icon` (or any other rule) governs. Always decorative:
 * `aria-hidden` is unconditional, so every icon-only control must carry its own
 * `aria-label`.
 */

const PATHS = {
    /** Sidebar / history toggle. */
    'panel-left': (
        <>
            <rect x="3" y="3" width="18" height="18" rx="2" />
            <path d="M9 3v18" />
        </>
    ),
    /** Theme cycling — a disc half-filled, the conventional "contrast" mark. */
    contrast: (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="M12 3a9 9 0 0 0 0 18z" fill="currentColor" stroke="none" />
        </>
    ),
    /** Start a new conversation. */
    compose: (
        <>
            <path d="M11 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5" />
            <path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4z" />
        </>
    ),
    /** Header overflow menu (three dots). */
    more: (
        <>
            <circle cx="5" cy="12" r="1.2" fill="currentColor" stroke="none" />
            <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none" />
            <circle cx="19" cy="12" r="1.2" fill="currentColor" stroke="none" />
        </>
    ),
    download: (
        <>
            <path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3" />
            <path d="M12 4v11" />
            <path d="m7 10 5 5 5-5" />
        </>
    ),
    /** The desktop app (ADR 0275) — a screen on its stand. */
    monitor: (
        <>
            <rect x="3" y="4" width="18" height="12" rx="2" />
            <path d="M8 20h8" />
            <path d="M12 16v4" />
        </>
    ),
    'bar-chart': (
        <>
            <path d="M4 20v-7" />
            <path d="M10 20V7" />
            <path d="M16 20v-9" />
            <path d="M22 20V4" />
        </>
    ),
    flag: (
        <>
            <path d="M5 4v17" />
            <path d="M5 4h13l-2.5 4.5L18 13H5" />
        </>
    ),
    bookmark: <path d="M6 3h12v18l-6-4-6 4z" />,
    clock: (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="M12 7v5l3 2" />
        </>
    ),
    link: (
        <>
            <path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1" />
            <path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" />
        </>
    ),
    sparkles: (
        <>
            <path d="M12 3v4" />
            <path d="M12 17v4" />
            <path d="M3 12h4" />
            <path d="M17 12h4" />
            <path d="m6 6 2.5 2.5" />
            <path d="m15.5 15.5 2.5 2.5" />
            <path d="m6 18 2.5-2.5" />
            <path d="m15.5 8.5 2.5-2.5" />
        </>
    ),
    settings: (
        <>
            <circle cx="12" cy="12" r="3" />
            <path d="M12 2v3" />
            <path d="M12 19v3" />
            <path d="M2 12h3" />
            <path d="M19 12h3" />
            <path d="m4.9 4.9 2.2 2.2" />
            <path d="m16.9 16.9 2.2 2.2" />
            <path d="m4.9 19.1 2.2-2.2" />
            <path d="m16.9 7.1 2.2-2.2" />
        </>
    ),
    search: (
        <>
            <circle cx="11" cy="11" r="7" />
            <path d="m20 20-3.5-3.5" />
        </>
    ),
    compass: (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="m15.5 8.5-2 5-5 2 2-5z" />
        </>
    ),
    megaphone: (
        <>
            <path d="M3 10v4a1 1 0 0 0 1 1h3l6 4V5L7 9H4a1 1 0 0 0-1 1z" />
            <path d="M17 9a4 4 0 0 1 0 6" />
        </>
    ),
    plus: (
        <>
            <path d="M12 5v14" />
            <path d="M5 12h14" />
        </>
    ),
    x: (
        <>
            <path d="M18 6 6 18" />
            <path d="m6 6 12 12" />
        </>
    ),
    'log-out': (
        <>
            <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
            <path d="m16 17 5-5-5-5" />
            <path d="M21 12H9" />
        </>
    ),
    share: (
        <>
            <path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8" />
            <path d="m16 6-4-4-4 4" />
            <path d="M12 2v13" />
        </>
    ),
    /** The row's actions menu — one trigger standing in for share/rename/delete. */
    ellipsis: (
        <>
            <circle cx="5" cy="12" r="1.4" fill="currentColor" stroke="none" />
            <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none" />
            <circle cx="19" cy="12" r="1.4" fill="currentColor" stroke="none" />
        </>
    ),
    pencil: (
        <>
            <path d="M17 3a2.85 2.85 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5z" />
            <path d="m15 5 4 4" />
        </>
    ),
    trash: (
        <>
            <path d="M3 6h18" />
            <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
            <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
        </>
    ),
    /** Connections / integrations. */
    plug: (
        <>
            <path d="M12 22v-5" />
            <path d="M9 8V2" />
            <path d="M15 8V2" />
            <path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8z" />
        </>
    ),
    bug: (
        <>
            <path d="M8 2h8" />
            <path d="M9 6h6a3 3 0 0 1 3 3v5a6 6 0 0 1-12 0V9a3 3 0 0 1 3-3z" />
            <path d="M3 11h3" />
            <path d="M18 11h3" />
            <path d="M3 19h3.5" />
            <path d="M17.5 19H21" />
        </>
    ),
    refresh: (
        <>
            <path d="M3 12a9 9 0 0 1 15-6.7L21 8" />
            <path d="M21 3v5h-5" />
            <path d="M21 12a9 9 0 0 1-15 6.7L3 16" />
            <path d="M3 21v-5h5" />
        </>
    ),
    'arrow-down': (
        <>
            <path d="M12 5v14" />
            <path d="m19 12-7 7-7-7" />
        </>
    ),
    /** Send. */
    'arrow-up': (
        <>
            <path d="M12 19V5" />
            <path d="m5 12 7-7 7 7" />
        </>
    ),
    /** Stop a run in progress — filled, so it reads as a state and not another outline glyph. */
    stop: <rect x="6" y="6" width="12" height="12" rx="1.5" fill="currentColor" />,
    /** Disclosure. Rotated by CSS when the section it heads is open. */
    'chevron-right': <path d="m9 18 6-6-6-6" />,
    /** A picker that opens a menu (the composer's model and reasoning pickers). */
    'chevron-down': <path d="m6 9 6 6 6-6" />,
    /** A pick that is the current one. */
    check: <path d="m5 12 5 5L20 7" />,
    /** Copy to the clipboard — two stacked sheets. */
    copy: (
        <>
            <rect x="9" y="9" width="12" height="12" rx="2" />
            <path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1" />
        </>
    ),

    /* The composer's turn controls (ADR 0142): which model, how hard it thinks. */
    /** Model choice — a chip. */
    cpu: (
        <>
            <rect x="5" y="5" width="14" height="14" rx="2" />
            <rect x="9" y="9" width="6" height="6" />
            <path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3" />
        </>
    ),
    /** Reasoning effort — a gauge. */
    gauge: (
        <>
            <path d="M4 15a8 8 0 1 1 16 0" />
            <path d="m12 15 4-5" />
            <circle cx="12" cy="15" r="1" fill="currentColor" />
        </>
    ),
    /** Deep thinking — a brain-ish knot. */
    brain: (
        <>
            <path d="M9.5 3a2.5 2.5 0 0 0-2.4 3.2A3 3 0 0 0 5 9a3 3 0 0 0 .5 5.6A3 3 0 0 0 9 19h1V3z" />
            <path d="M14.5 3a2.5 2.5 0 0 1 2.4 3.2A3 3 0 0 1 19 9a3 3 0 0 1-.5 5.6A3 3 0 0 1 15 19h-1V3z" />
        </>
    ),

    /* Task / subagent status. One family, so a plan reads as a single column of marks rather than
       four unrelated symbols — which is what the `● ◐ ✕ ○` text glyphs looked like, and those also
       rendered at different weights depending on the platform's fallback font. */
    'circle-pending': <circle cx="12" cy="12" r="9" />,
    'circle-running': (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none" />
        </>
    ),
    'circle-done': (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="m8.5 12 2.5 2.5 4.5-5" />
        </>
    ),
    'circle-failed': (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="m9 9 6 6" />
            <path d="m15 9-6 6" />
        </>
    ),
    /** Something kept to its owner. */
    lock: (
        <>
            <rect x="4" y="11" width="16" height="10" rx="2" />
            <path d="M8 11V7a4 4 0 0 1 8 0v4" />
        </>
    ),
    /** A note that explains, not warns. */
    info: (
        <>
            <circle cx="12" cy="12" r="9" />
            <path d="M12 11v5M12 8h.01" />
        </>
    ),
    /** Something a group of people sees. */
    users: (
        <>
            <circle cx="9" cy="8" r="3.5" />
            <path d="M2.5 20a6.5 6.5 0 0 1 13 0" />
            <path d="M16 4.5a3.5 3.5 0 0 1 0 7" />
            <path d="M18 14.5a6.5 6.5 0 0 1 3.5 5.5" />
        </>
    ),
    paperclip: (
        <path d="M21.4 11.05 12.25 20.2a6 6 0 0 1-8.49-8.49l9.2-9.19a4 4 0 0 1 5.65 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
    ),
} as const

export type IconName = keyof typeof PATHS

export function Icon({ name }: { name: IconName }) {
    return (
        <svg
            aria-hidden
            className="agui-icon"
            viewBox="0 0 24 24"
            width="1em"
            height="1em"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
        >
            {PATHS[name]}
        </svg>
    )
}
