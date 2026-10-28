import { useId } from 'react'
import type { ConsentMode } from './api'
import { SectionHeading, SegmentedChoice, Switch } from './controls'
import { COPY } from './copy'

/**
 * The "Settings" section: the user's own switch and, when the deployment offers both, the choice
 * between being asked first and saving at once (ADR 0191). The choice stays in place while memory
 * is off, since it is the mode that applies once memory is back on.
 */
export function MemorySettings({
    enabled,
    consent,
    consentModes,
    onToggle,
    onConsent,
}: {
    /** `null` until the server answered, which keeps the switch disabled. */
    enabled: boolean | null
    consent: ConsentMode | null
    consentModes: ConsentMode[]
    onToggle: (enabled: boolean) => void
    onConsent: (mode: ConsentMode) => void
}) {
    const consentTitle = useId()
    return (
        <section>
            <SectionHeading title={COPY.panel.settings} count={null} />
            <div className="divide-y divide-line overflow-hidden rounded-lg border border-line bg-surface">
                <div className="flex items-center gap-4 px-4 py-3.5">
                    <div className="min-w-0 flex-1">
                        <p className="text-[14.5px] font-medium text-ink">{COPY.panel.useMemory}</p>
                        <p className="mt-0.5 text-[13px] text-ink-muted">{COPY.panel.useMemoryHint}</p>
                    </div>
                    <Switch
                        checked={enabled ?? true}
                        label={COPY.panel.useMemory}
                        disabled={enabled === null}
                        onChange={onToggle}
                    />
                </div>
                {consent !== null && consentModes.length > 1 && (
                    <div className="flex items-center gap-4 px-4 py-3.5 max-sm:flex-wrap" data-testid="memory-consent">
                        <div className="min-w-0 flex-1">
                            <p id={consentTitle} className="text-[14.5px] font-medium text-ink">
                                {COPY.panel.consentTitle}
                            </p>
                            <p className="mt-0.5 text-[13px] text-ink-muted">{COPY.panel.consentHint}</p>
                        </div>
                        <SegmentedChoice
                            name="memory-consent"
                            labelledBy={consentTitle}
                            options={consentModes.map((mode) => ({ value: mode, label: COPY.panel.consent[mode] }))}
                            current={consent}
                            onChange={onConsent}
                        />
                    </div>
                )}
            </div>
            {enabled === false && (
                <p role="status" className="mt-3 rounded-lg border border-line bg-surface-sunken px-3 py-2.5 text-[13px] text-ink">
                    {COPY.panel.off}
                </p>
            )}
        </section>
    )
}
