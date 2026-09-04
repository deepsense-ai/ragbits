/**
 * The from/to controls both listings narrow by. One component so the two tabs ask the question the
 * same way — and so the hours are visibly *within* each day rather than reading as one long span.
 */
import { EMPTY_RANGE, type TimeRange, rangeIsSet } from './timeRange'

export function RangePicker({
    range,
    onChange,
    label,
}: {
    range: TimeRange
    onChange: (range: TimeRange) => void
    /** What the dates are about — "Active" for conversations, "Filed" for reports. */
    label: string
}) {
    const set = (patch: Partial<TimeRange>) => onChange({ ...range, ...patch })
    return (
        <div className="rangePicker">
            <span className="rangeLabel">{label}</span>
            <input
                type="date"
                value={range.from}
                onChange={(e) => set({ from: e.target.value })}
                aria-label={`${label} from date`}
            />
            <span className="rangeDash">–</span>
            <input
                type="date"
                value={range.to}
                onChange={(e) => set({ to: e.target.value })}
                aria-label={`${label} to date`}
            />
            <span className="rangeLabel">between</span>
            <input
                type="time"
                value={range.fromHour}
                onChange={(e) => set({ fromHour: e.target.value })}
                aria-label={`${label} from time of day`}
            />
            <span className="rangeDash">–</span>
            <input
                type="time"
                value={range.toHour}
                onChange={(e) => set({ toHour: e.target.value })}
                aria-label={`${label} to time of day`}
            />
            {rangeIsSet(range) && (
                <button type="button" onClick={() => onChange(EMPTY_RANGE)}>
                    clear
                </button>
            )}
        </div>
    )
}
