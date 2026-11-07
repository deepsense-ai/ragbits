/**
 * The extensions a project announces from its live configuration, and — for the ones its
 * application put behind a feature flag (ADR 0166) — the switch that turns one on or off while the
 * project runs.
 *
 * The list comes from the launcher's `/api/plugins`; the flags from the project itself, through the
 * signed relay at `/api/agents/{name}/features`. Reading them needs `features.read` for the project,
 * switching one `features.manage`; without the second the switch is shown and disabled. A project
 * that serves no flag route (an older ragbits) or is not running simply shows no switches.
 *
 * A switch applies to the project's server at once: routes, turn hooks and tools. The chat UI reads
 * its configuration when it loads, so an open chat shows the change on its next reload.
 */
import { useCallback, useEffect, useState } from 'react'

import { FEATURES_MANAGE, FEATURES_READ, allows, type Permissions } from '../permissions'
import './plugins.css'

/** One extension the project announces; `enabled` is the availability rule of ADR 0104 (present and not switched off). */
export type Plugin = { id: string; projects: string[]; ui_enabled: boolean; enabled?: boolean }

/** One flagged extension as the project's `/api/console/features` lists it. */
export type FeatureFlag = {
    id: string
    enabled: boolean
    default: boolean
    updated_at: string | null
    updated_by: string | null
}

const featuresUrl = (project: string) => `/api/agents/${encodeURIComponent(project)}/features`

/** Where the switch's current position came from, in one line. */
export const flagProvenance = (flag: FeatureFlag): string =>
    flag.updated_by || flag.updated_at
        ? `Switched ${flag.enabled ? 'on' : 'off'}${flag.updated_by ? ` by ${flag.updated_by}` : ''}${
              flag.updated_at ? ` · ${new Date(flag.updated_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}` : ''
          }`
        : `Default ${flag.default ? 'on' : 'off'}`

export function PluginsPage({ plugins, project, permissions }: { plugins: Plugin[]; project: string; permissions?: Permissions }) {
    const read = Boolean(project) && allows(permissions, FEATURES_READ)
    const manage = Boolean(project) && allows(permissions, FEATURES_MANAGE)
    const [flags, setFlags] = useState<Record<string, FeatureFlag>>({})
    const [pending, setPending] = useState<string[]>([])
    const [error, setError] = useState('')

    const load = useCallback(async () => {
        if (!read) {
            setFlags({})
            return
        }
        try {
            const response = await fetch(featuresUrl(project))
            if (!response.ok) {
                setFlags({})
                return
            }
            const body = (await response.json()) as { features: FeatureFlag[] }
            setFlags(Object.fromEntries(body.features.map((flag) => [flag.id, flag])))
        } catch {
            setFlags({})
        }
    }, [project, read])
    useEffect(() => {
        void load()
    }, [load])

    const toggle = async (flag: FeatureFlag) => {
        setPending((ids) => [...ids, flag.id])
        setError('')
        try {
            const response = await fetch(`${featuresUrl(project)}/${encodeURIComponent(flag.id)}`, {
                method: 'PUT',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ enabled: !flag.enabled }),
            })
            if (!response.ok) throw new Error((await response.text()).trim() || `${response.status}`)
            const saved = (await response.json()) as FeatureFlag
            setFlags((current) => ({ ...current, [saved.id]: saved }))
        } catch (cause) {
            setError(`Could not switch ${flag.id}: ${cause instanceof Error ? cause.message : String(cause)}`)
        } finally {
            setPending((ids) => ids.filter((id) => id !== flag.id))
        }
    }

    const own = plugins.filter((plugin) => !project || plugin.projects.includes(project))
    // A flagged extension is always announced; listed anyway should a stale plugin list lag behind.
    const listed: Plugin[] = [
        ...own,
        ...Object.keys(flags)
            .filter((id) => !own.some((plugin) => plugin.id === id))
            .map((id) => ({ id, projects: [project], ui_enabled: false })),
    ]
    const flagged = Object.keys(flags).length
    return (
        <main className="pluginsPage">
            <header>
                <div>
                    <p className="eyebrow">Project · Extensions</p>
                    <h1>Plugins</h1>
                    <p>
                        The system extensions {project ? <b>{project}</b> : 'your running projects'} announced from its live
                        configuration. A plugin appears here once the project is running and declares it.
                    </p>
                </div>
            </header>
            <section className="panel" style={{ marginTop: 26 }}>
                <div className="panelHead">
                    <div>
                        <h2>Installed and available</h2>
                        <p>
                            {listed.length
                                ? `${listed.length} plugin${listed.length === 1 ? '' : 's'} announced.`
                                : 'No running project has announced a plugin yet.'}
                            {flagged
                                ? ` ${flagged} behind a feature flag — a switch applies to the server at once and to an open chat on its next reload.`
                                : ''}
                        </p>
                    </div>
                </div>
                {error && (
                    <p role="alert" className="error">
                        {error}
                    </p>
                )}
                {listed.length ? (
                    <div className="pluginList">
                        {listed.map((plugin) => {
                            const flag = flags[plugin.id]
                            return (
                                <div className="pluginRow" key={plugin.id}>
                                    <div className="pluginIcon">{plugin.id.slice(0, 1).toUpperCase()}</div>
                                    <div>
                                        <h3>{plugin.id}</h3>
                                        {(plugin.projects.length > 1 || plugin.projects[0] !== project) && <p>{plugin.projects.join(', ')}</p>}
                                        {flag && <p className="flagProvenance">{flagProvenance(flag)}</p>}
                                    </div>
                                    <span className={`pill${plugin.ui_enabled ? ' enabled' : ''}`}>
                                        {plugin.ui_enabled ? 'UI enabled' : 'server extension'}
                                    </span>
                                    {flag && (
                                        <label className="featureSwitch" title={manage ? undefined : 'Switching needs the features.manage permission'}>
                                            <span data-on={flag.enabled ? 'true' : undefined}>{flag.enabled ? 'On' : 'Off'}</span>
                                            <input
                                                type="checkbox"
                                                role="switch"
                                                className="switch"
                                                aria-label={`Feature flag ${plugin.id}`}
                                                aria-checked={flag.enabled}
                                                checked={flag.enabled}
                                                disabled={!manage || pending.includes(plugin.id)}
                                                onChange={() => void toggle(flag)}
                                            />
                                        </label>
                                    )}
                                </div>
                            )
                        })}
                    </div>
                ) : (
                    <div className="empty">Start the project with installed extensions to see them here.</div>
                )}
            </section>
        </main>
    )
}
