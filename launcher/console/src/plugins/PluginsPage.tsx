/**
 * The extensions a project announces from its live configuration, and — for the ones its
 * application put behind a feature flag — the switch that turns one on or off while the
 * project runs.
 *
 * The list comes from the launcher's `/api/plugins`; the flags from the project itself, through the
 * signed relay at `/api/agents/{name}/features`. Reading them needs `features.read` for the project,
 * switching one `features.manage`; without the second the switch is shown and disabled. A project
 * that serves no flag route (an older ragbits) or is not running simply shows no switches.
 *
 * A switch applies to the project's server at once: routes, turn hooks and tools. The chat UI reads
 * its configuration when it loads, so an open chat shows the change on its next reload.
 *
 * Below them, the theme menu: the themes the project added, any of which the operator
 * may wear in the console in place of the project's own pick — in this browser only.
 */
import { useCallback, useEffect, useState } from 'react'

import type { ConsoleScheme, ConsoleTheme, ThemeChoice } from '../console/theme'
import { PROJECT_CHOICE, schemeFor } from '../console/theme'
import { FEATURES_MANAGE, FEATURES_READ, allows, type Permissions } from '../permissions'
import './plugins.css'

/** One extension the project announces; `enabled` is the availability rule (present and not switched off). */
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

/** What the theme menu needs: the themes on offer, the project's own pick, and the operator's. */
export type ThemeMenu = {
    offered: ConsoleTheme[]
    project: ConsoleTheme | null
    choice: ThemeChoice
    choose: (choice: ThemeChoice) => void
}

const SCHEMES: { value: ConsoleScheme; label: string }[] = [
    { value: 'light', label: 'Light' },
    { value: 'dark', label: 'Dark' },
    { value: 'system', label: 'Follow system' },
]

/** A small preview of a theme: its ground, a surface and its accent. */
function Swatch({ theme }: { theme: ConsoleTheme | null }) {
    const tokens = theme?.tokens.light ?? {}
    return (
        <span className="themeSwatch" aria-hidden="true" style={{ background: tokens['--ground'] ?? '#f5f7fb' }}>
            <span style={{ background: tokens['--surface'] ?? '#fff', borderColor: tokens['--line'] ?? '#e3e8f2' }} />
            <span style={{ background: tokens['--accent'] ?? '#1b54ff' }} />
        </span>
    )
}

export function ThemesPanel({ menu }: { menu: ThemeMenu }) {
    const { offered, project, choice, choose } = menu
    const selected = (option: ThemeChoice['kind'], id?: string) =>
        choice.kind === option && (choice.kind !== 'theme' || choice.id === id)
    // A pick of a theme the project no longer offers wears the project's own: show that.
    const stale = choice.kind === 'theme' && !offered.some((theme) => theme.id === choice.id)
    const projectLook = project ? `${project.label}${project.tokens.dark ? ` · ${project.scheme}` : ''}` : "the console's own look"
    return (
        <section className="panel themesPanel" style={{ marginTop: 18 }}>
            <div className="panelHead">
                <div>
                    <h2>Themes</h2>
                    <p>
                        {offered.length
                            ? `${offered.length} theme${offered.length === 1 ? '' : 's'} added to this project. Pick the look the console wears — in this browser only.`
                            : 'This project added no theme. Add one with app.add_theme() to offer it here.'}
                    </p>
                </div>
            </div>
            <div className="themeList" role="radiogroup" aria-label="Console theme">
                <label className="themeRow">
                    <input
                        type="radio"
                        name="console-theme"
                        checked={selected('project') || stale}
                        onChange={() => choose(PROJECT_CHOICE)}
                    />
                    <Swatch theme={project} />
                    <div>
                        <h3>Project default</h3>
                        <p>Follows the project: {projectLook}</p>
                    </div>
                </label>
                <label className="themeRow">
                    <input type="radio" name="console-theme" checked={selected('console')} onChange={() => choose({ kind: 'console' })} />
                    <Swatch theme={null} />
                    <div>
                        <h3>Console</h3>
                        <p>The console's own look</p>
                    </div>
                </label>
                {offered.map((theme) => {
                    const on = choice.kind === 'theme' && choice.id === theme.id
                    const scheme = on ? schemeFor(theme, choice.scheme) : theme.scheme
                    return (
                        <div className="themeRow" key={theme.id}>
                            <label>
                                <input
                                    type="radio"
                                    name="console-theme"
                                    checked={on}
                                    onChange={() => choose({ kind: 'theme', id: theme.id, scheme: theme.scheme })}
                                />
                                <Swatch theme={theme} />
                                <div>
                                    <h3>{theme.label}</h3>
                                    <p>
                                        {theme.id}
                                        {theme.tokens.dark ? '' : ' · light only'}
                                    </p>
                                </div>
                            </label>
                            {theme.tokens.dark && (
                                <select
                                    aria-label={`${theme.label} scheme`}
                                    value={scheme}
                                    onChange={(event) =>
                                        choose({ kind: 'theme', id: theme.id, scheme: event.target.value as ConsoleScheme })
                                    }
                                >
                                    {SCHEMES.map((option) => (
                                        <option key={option.value} value={option.value}>
                                            {option.label}
                                        </option>
                                    ))}
                                </select>
                            )}
                        </div>
                    )
                })}
            </div>
        </section>
    )
}

// Project code must never execute in the operator origin. A panel gets no
// launcher credentials, ambient network access or parent DOM access.
const panelPolicy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">`

export function PluginsPage({
    plugins,
    project,
    permissions,
    themes,
}: {
    plugins: Plugin[]
    project: string
    permissions?: Permissions
    themes?: ThemeMenu
}) {
    const read = Boolean(project) && allows(permissions, FEATURES_READ)
    const manage = Boolean(project) && allows(permissions, FEATURES_MANAGE)
    const [panels, setPanels] = useState<Record<string, string>>({})
    const [flags, setFlags] = useState<Record<string, FeatureFlag>>({})
    const [pending, setPending] = useState<string[]>([])
    const [error, setError] = useState('')

    const load = useCallback(async (signal?: AbortSignal) => {
        if (!read) {
            setPanels({})
            setFlags({})
            return
        }
        try {
            const response = await fetch(featuresUrl(project), { signal })
            if (!response.ok) {
                setPanels({})
                setFlags({})
                return
            }
            const body = (await response.json()) as { features: FeatureFlag[]; panels?: Record<string, string> }
            if (signal?.aborted) return
            setPanels(body.panels ?? {})
            setFlags(Object.fromEntries(body.features.map((flag) => [flag.id, flag])))
        } catch {
            if (signal?.aborted) return
            setPanels({})
            setFlags({})
        }
    }, [project, read])
    useEffect(() => {
        const controller = new AbortController()
        setPanels({})
        void load(controller.signal)
        return () => controller.abort()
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
            if (saved.enabled) await load()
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
            {read && Object.entries(panels).map(([id, html]) =>
                typeof html === 'string' && flags[id]?.enabled !== false &&
                listed.some(plugin => plugin.id === id && (flags[id]?.enabled ?? plugin.enabled) !== false) && (
                    <details key={id} className="panel extensionPanel">
                        <summary>{id} panel</summary>
                        <iframe title={id + ' extension'} sandbox="allow-scripts" referrerPolicy="no-referrer"
                            loading="lazy" srcDoc={panelPolicy + html} />
                    </details>
                )
            )}
            {themes && <ThemesPanel menu={themes} />}
        </main>
    )
}
