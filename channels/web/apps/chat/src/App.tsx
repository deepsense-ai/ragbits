import { ChatWidget } from '@ragbits/chat'
import { endpointAtBase, runtimeBasePath } from './basePath'

// Same-origin by default: served by the ragbits server (`app.set_frontend(...)`) these hit the
// host that set the session cookie, and under the Vite dev server the proxy in vite.config.ts
// forwards them to the backend. Absolute VITE_AGUI_URL/VITE_API_URL overrides still win — but a
// cross-origin API means cross-origin cookies (SameSite), so prefer keeping one origin.
//
// Derived from the page's own directory, not hard-coded to the origin root, so the same build
// works at `/` and behind the launcher's path prefix (`/{agent}/` → `/{agent}/agui`).
// `document.baseURI`, not `location.pathname`: on a deep link (`/conversation/{id}`) the server
// serves the shell with a `<base>` pointing back at the mount, and that is the directory to use.
const PREFIX = runtimeBasePath(new URL(document.baseURI).pathname)
const AGUI_URL: string =
    import.meta.env.VITE_AGUI_URL ?? endpointAtBase(PREFIX, '/agui')
// The history API lives on the same origin as the run endpoint.
const API_URL: string =
    import.meta.env.VITE_API_URL ?? AGUI_URL.replace(/\/agui\/?$/, '')

// A server running without Google SSO prints an invitation link (`/?invite=<token>`). The token is
// a signed embed token; passed to the widget it rides every request as `Authorization: Bearer`,
// replacing the cookie session — and its presence also bypasses the sign-in gate.
const inviteToken =
    new URLSearchParams(window.location.search).get('invite') ?? undefined

/** The standalone app is just the widget in its full-page variant; the same
 *  component embeds in other apps — see embed.html for the demo. */
export function App() {
    return (
        <ChatWidget
            url={AGUI_URL}
            apiUrl={API_URL}
            variant="full"
            token={inviteToken}
        />
    )
}
