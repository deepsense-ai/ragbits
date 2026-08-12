import { sparklinePoints } from './format'

/**
 * A tiny inline usage chart: one polyline plus a soft area fill, sized by the caller. Colors come
 * from CSS (`.spark` strokes `currentColor`), so the same component reads on a card and a panel.
 */
export function Sparkline({
    values,
    width = 120,
    height = 28,
    label,
}: {
    values: number[]
    width?: number
    height?: number
    label: string
}) {
    const points = sparklinePoints(values, width, height)
    if (!points) return null
    const area = `${points} ${width - 2},${height} 2,${height}`
    return (
        <svg
            className="spark"
            width={width}
            height={height}
            viewBox={`0 0 ${width} ${height}`}
            role="img"
            aria-label={label}
            preserveAspectRatio="none"
        >
            <polygon className="sparkArea" points={area} />
            <polyline className="sparkLine" points={points} fill="none" />
        </svg>
    )
}
