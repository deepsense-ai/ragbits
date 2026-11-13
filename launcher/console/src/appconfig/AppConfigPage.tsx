/**
 * A project's app config (ADR 0279): every value its `rb2.AppConfig` class declares, where each
 * came from, and — for the fields the class marked editable — a way to change one while it runs.
 *
 * Listing needs `config.read`; changing or resetting a value needs `config.manage`. A change applies
 * to the running server at once and wins over the environment and the default until it is reset.
 * A value the project reads only at boot is not editable — the class decides, not the console. A
 * secret shows only whether it is set.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'

import { CONFIG_MANAGE, CONFIG_READ, allows, type Permissions } from '../permissions'
import {
  configApi,
  draftOf,
  editorFor,
  parseDraft,
  provenance,
  shown,
  type AppConfigListing,
  type ConfigField,
  type Editor,
} from './api'
import '../plugins/plugins.css'
import './appconfig.css'

function EditableRow({
  field,
  manage,
  save,
  reset,
}: {
  field: ConfigField
  manage: boolean
  save: (field: ConfigField, value: unknown) => Promise<string | null>
  reset: (field: ConfigField) => Promise<string | null>
}) {
  const editor: Editor = editorFor(field.schema)
  const current = draftOf(editor, field.value)
  const [draft, setDraft] = useState(current)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => setDraft(current), [current])

  const run = async (action: () => Promise<string | null>) => {
    setBusy(true)
    setError('')
    const failed = await action()
    setBusy(false)
    if (failed) setError(failed)
  }
  const submit = () => {
    const parsed = parseDraft(editor, draft)
    if ('error' in parsed) {
      setError(parsed.error)
      return
    }
    void run(() => save(field, parsed.value))
  }
  const label = `${field.label} value`
  const choices = Array.isArray(field.schema.enum) ? (field.schema.enum as unknown[]) : []
  const input =
    editor === 'boolean' ? (
      <label className="featureSwitch">
        <span data-on={draft === 'true' ? 'true' : undefined}>{draft === 'true' ? 'On' : 'Off'}</span>
        <input
          type="checkbox"
          role="switch"
          className="switch"
          aria-label={label}
          checked={draft === 'true'}
          disabled={!manage || busy}
          onChange={(event) => setDraft(String(event.target.checked))}
        />
      </label>
    ) : editor === 'choice' ? (
      <select aria-label={label} value={draft} disabled={!manage || busy} onChange={(event) => setDraft(event.target.value)}>
        {choices.map((choice) => (
          <option key={String(choice)} value={String(choice)}>
            {String(choice)}
          </option>
        ))}
      </select>
    ) : editor === 'json' ? (
      <textarea aria-label={label} rows={4} value={draft} disabled={!manage || busy} onChange={(event) => setDraft(event.target.value)} />
    ) : (
      <input
        aria-label={label}
        type={editor === 'text' ? 'text' : 'number'}
        step={editor === 'integer' ? 1 : 'any'}
        min={typeof field.schema.minimum === 'number' ? field.schema.minimum : undefined}
        max={typeof field.schema.maximum === 'number' ? field.schema.maximum : undefined}
        value={draft}
        disabled={!manage || busy}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter') submit()
        }}
      />
    )
  return (
    <div className="configRow editable">
      <div className="configWhat">
        <h3>{field.label}</h3>
        <p>
          <code>{field.name}</code>
          {field.env && (
            <>
              {' · '}
              <code>{field.env}</code>
            </>
          )}
        </p>
        {field.description && <p className="configHelp">{field.description}</p>}
        <p className="configSource" data-source={field.source}>
          {provenance(field)}
          {field.source !== 'default' && field.default !== null && ` · default ${JSON.stringify(field.default)}`}
        </p>
        {error && (
          <p role="alert" className="configError">
            {error}
          </p>
        )}
      </div>
      <div className="configEdit" title={manage ? undefined : 'Changing a value needs the config.manage permission'}>
        {input}
        <div className="configActions">
          <button type="button" className="btn primary" disabled={!manage || busy || draft === current} onClick={submit}>
            Save
          </button>
          {field.source === 'console' && (
            <button type="button" className="btn quiet" disabled={!manage || busy} onClick={() => void run(() => reset(field))}>
              Reset
            </button>
          )}
        </div>
      </div>
    </div>
  )
}

export function AppConfigPage({ project, permissions }: { project: string; permissions?: Permissions }) {
  const read = allows(permissions, CONFIG_READ)
  const manage = allows(permissions, CONFIG_MANAGE)
  const api = useMemo(() => configApi(project), [project])
  const [listing, setListing] = useState<AppConfigListing | null>(null)
  const [loadError, setLoadError] = useState('')

  const load = useCallback(async () => {
    setLoadError('')
    try {
      setListing(await api.list())
    } catch (cause) {
      setListing(null)
      setLoadError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [api])
  useEffect(() => {
    if (read) void load()
  }, [load, read])

  const replace = (saved: ConfigField) =>
    setListing((current) =>
      current ? { ...current, fields: current.fields.map((field) => (field.name === saved.name ? saved : field)) } : current,
    )
  const attempt = async (action: () => Promise<ConfigField>): Promise<string | null> => {
    try {
      replace(await action())
      return null
    } catch (cause) {
      return cause instanceof Error ? cause.message : String(cause)
    }
  }

  if (!read) return <main><p className="error">App config access is required to read a project's values.</p></main>
  const editable = listing?.fields.filter((field) => field.editable) ?? []
  const fixed = listing?.fields.filter((field) => !field.editable) ?? []
  return (
    <main className="appConfigPage">
      <header>
        <div>
          <p className="eyebrow">Project · Configuration</p>
          <h1>App config</h1>
          <p>
            Every value <b>{project}</b> declares in its app config class{listing ? <> (<code>{listing.config}</code>)</> : null}, and where
            each one came from. A change applies to the running server at once and wins over the environment and the default until it
            is reset.
          </p>
        </div>
      </header>
      {loadError && (
        <section className="panel" style={{ marginTop: 26 }}>
          <div className="empty">
            <b>{loadError}</b>
            <button type="button" className="btn" onClick={() => void load()}>
              Retry
            </button>
          </div>
        </section>
      )}
      {listing && (
        <>
          <section className="panel" style={{ marginTop: 26 }}>
            <div className="panelHead">
              <div>
                <h2>Editable</h2>
                <p>
                  {editable.length
                    ? `${editable.length} value${editable.length === 1 ? '' : 's'} the class marked rb2.Editable().`
                    : 'The class marks no value editable. Annotate a field with rb2.Editable() to change it here.'}
                </p>
              </div>
            </div>
            {editable.map((field) => (
              <EditableRow
                key={field.name}
                field={field}
                manage={manage}
                save={(target, value) => attempt(() => api.set(target.name, value))}
                reset={(target) => attempt(() => api.reset(target.name))}
              />
            ))}
          </section>
          <section className="panel">
            <div className="panelHead">
              <div>
                <h2>Read-only</h2>
                <p>Set in code, or by the environment variable a field names. A secret shows only whether it is set.</p>
              </div>
            </div>
            {fixed.map((field) => (
              <div className="configRow" key={field.name}>
                <div className="configWhat">
                  <h3>{field.label}</h3>
                  <p>
                    <code>{field.name}</code>
                    {field.env && (
                      <>
                        {' · '}
                        <code>{field.env}</code>
                      </>
                    )}
                  </p>
                  {field.description && <p className="configHelp">{field.description}</p>}
                </div>
                <div className="configValue">
                  <span className={field.secret ? `pill${field.set ? ' enabled' : ''}` : 'configShown'}>{shown(field)}</span>
                  <p className="configSource" data-source={field.source}>
                    {provenance(field)}
                  </p>
                </div>
              </div>
            ))}
          </section>
        </>
      )}
    </main>
  )
}
