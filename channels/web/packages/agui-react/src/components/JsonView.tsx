export interface JsonViewProps {
    value: unknown
    className?: string
}

/** Pretty-printed JSON payload, horizontally scrollable inside its card. */
export function JsonView({ value, className = '' }: JsonViewProps) {
    return (
        <pre className={`agui-json ${className}`.trim()}>
            {JSON.stringify(value, null, 2)}
        </pre>
    )
}

/** Format a (possibly partial) JSON string for display. */
export function tryFormatJson(raw: string): string {
    try {
        return JSON.stringify(JSON.parse(raw), null, 2)
    } catch {
        return raw
    }
}
