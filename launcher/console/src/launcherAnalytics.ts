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

/** Where the console discovers a project's application datasets — authenticated, like the facts. */
export function datasetsPath(project: string): string {
    return `/ragbits/api/agents/${encodeURIComponent(project)}/analytics/datasets`
}

/** Where the console reads panels an application's earlier dashboard saved, mapped onto its datasets. */
export function datasetImportsPath(project: string): string {
    return `${datasetsPath(project)}/imports`
}

/** Where the console reads one dataset. The id is validated by the launcher before it is relayed. */
export function datasetQueryPath(project: string, dataset: string): string {
    return `${datasetsPath(project)}/${encodeURIComponent(dataset)}/query`
}
