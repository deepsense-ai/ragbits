/**
 * The one place the console builds an analytics URL.
 *
 * A project serves its analytics read model at `/api/analytics/{facts,pulse}` and requires a token
 * the launcher signs. The console therefore asks the *launcher*, which authenticates the operator on
 * its own admin surface and signs the call onward. The public proxy path `/{project}/api/analytics/…`
 * reaches the same handler and does neither, which is why this function exists rather than a template
 * string at each call site — two spellings of a URL is how one of them ends up being the wrong one.
 */
export function analyticsPath(project: string, resource: 'facts' | 'pulse'): string {
    return `/ragbits/api/agents/${encodeURIComponent(project)}/analytics/${resource}`
}
