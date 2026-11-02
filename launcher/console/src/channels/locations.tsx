/**
 * A channel's shared locations (ADR 0198): the list an operator filters — requested, enabled, disabled —
 * and one place's detail: who it is, whether it is on, and four tabs — Access, Connections,
 * Conversations, Memory.
 *
 * Every control names the console permission it needs when the operator lacks it, and the launcher
 * refuses the same action without it either way. Each access part — roles, direct grants, denies —
 * saves on its own, naming only that part (ADR 0204). Enable, disable, unbind, revoke, cancelling a
 * consent and forgetting a memory each say what follows before they are confirmed.
 *
 * What a location's connection is in is the project's answer (ADR 0210): a lifecycle state, the
 * operator's last decision, and what the location's own turns last observed — never a claim that the
 * provider is healthy, which nothing here knows. Conversations and memory are read for this one
 * location from the project, behind their own permissions (ADR 0209); nothing is loaded for everyone
 * and filtered here.
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { useDialogFocus } from '../console/useDialogFocus'
import { conversationHref } from '../conversation/conversationState'
import {
  STATE_LABELS,
  connectionState,
  forgetLocationMemory,
  locationConversations,
  locationMemory,
  type ChannelActionRequest,
  type ChannelLocation,
  type ConnectionState,
  type ConsoleChannel,
  type LocationBinding,
  type LocationConversationPage,
  type LocationMemoryPage,
} from './api'

/** What the operator may do here; each `false` is said beside the control it disables. */
export interface LocationRights {
  manage: boolean
  roles: boolean
  scopes: boolean
  conversations: boolean
  memoryRead: boolean
  memoryManage: boolean
}

type Act = (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>

const NEEDS = {
  manage: 'Needs Manage channel locations',
  roles: 'Needs Manage project users',
  scopes: 'Needs Manage project scopes',
  conversations: 'Needs Read conversations',
  memoryRead: 'Needs Read location memory',
  memoryManage: 'Needs Forget location memory',
}

const PAGE = 25
const FILTERS = ['all', 'requested', 'enabled', 'disabled'] as const
type Filter = (typeof FILTERS)[number]
const FILTER_LABELS: Record<Filter, string> = { all: 'All', requested: 'Requested', enabled: 'Enabled', disabled: 'Disabled' }

function when(iso: string | null | undefined): string {
  if (!iso) return '—'
  const at = new Date(iso)
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleString()
}

function fact(location: ChannelLocation, label: string): string | null {
  return location.facts.find((entry) => entry.label === label)?.value ?? null
}

// --- the confirmation every consequential action goes through ---------------------------------------

interface Confirmation {
  title: string
  intro: string
  points: string[]
  ok: string
  danger?: boolean
  /** Offered as a pick in the dialog — named shared credentials (ADR 0211) — and handed to `run`. */
  choices?: { id: string; label: string; note?: string; disabled?: boolean }[]
  /** Resolves `false` — or throws — when it did not happen: the dialog then stays, to retry or cancel. */
  run: (choice?: string) => Promise<boolean>
}

/** An action posted through `act`, as a confirmation's `run`: `act` answers `null` when refused. */
const acted = (pending: Promise<Record<string, unknown> | null>) => pending.then((result) => result !== null)

function ConfirmDialog({ confirmation, close }: { confirmation: Confirmation; close: () => void }) {
  const focus = useDialogFocus(true)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState('')
  const [choice, setChoice] = useState(confirmation.choices?.find((option) => !option.disabled)?.id ?? '')
  return (
    <div className="backdrop locationBackdrop" onClick={() => !busy && close()} onKeyDown={(event) => event.key === 'Escape' && !busy && close()}>
      <section
        ref={focus}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={confirmation.title}
        className="locationDialog"
        onClick={(event) => event.stopPropagation()}
      >
        <h2>{confirmation.title}</h2>
        <p>{confirmation.intro}</p>
        <ul>
          {confirmation.points.map((point) => (
            <li key={point}>{point}</li>
          ))}
        </ul>
        {confirmation.choices && (
          <fieldset className="locationChoices" aria-label="Credential">
            {confirmation.choices.map((option) => (
              <label key={option.id}>
                <input
                  type="radio"
                  name="credential"
                  value={option.id}
                  disabled={option.disabled}
                  checked={choice === option.id}
                  onChange={() => setChoice(option.id)}
                />{' '}
                <b>{option.label}</b>
                {option.note && <small>{option.note}</small>}
              </label>
            ))}
          </fieldset>
        )}
        {failed && (
          <p role="alert" className="error">
            {failed}
          </p>
        )}
        <div className="locationDialogActions">
          <button type="button" className="btn" disabled={busy} onClick={close}>
            Cancel
          </button>
          <button
            type="button"
            className={confirmation.danger ? 'btn danger' : 'btn primary'}
            disabled={busy || (confirmation.choices !== undefined && !choice)}
            onClick={async () => {
              setBusy(true)
              setFailed('')
              let done = false
              try {
                done = await confirmation.run(confirmation.choices ? choice : undefined)
                if (!done) setFailed('That did not happen — the reason is shown on the page. Try again, or cancel.')
              } catch (cause) {
                setFailed(cause instanceof Error ? cause.message : String(cause))
              } finally {
                setBusy(false)
              }
              if (done) close()
            }}
          >
            {confirmation.ok}
          </button>
        </div>
      </section>
    </div>
  )
}

// --- the list ---------------------------------------------------------------------------------------

/** The locations list; opening one is the caller's — the location's detail takes the channel's whole pane. */
export function LocationsPanel({
  channel,
  rights,
  act,
  open,
}: {
  channel: ConsoleChannel
  rights: LocationRights
  act: Act
  open: (locationId: string) => void
}) {
  const locations = channel.locations ?? []
  const [filter, setFilter] = useState<Filter>('all')
  const [locationId, setLocationId] = useState('')
  const [kind, setKind] = useState('channel')
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const setOpen = open
  const count = (f: Filter) => locations.filter((location) => f === 'all' || location.status === f).length
  const shown = locations.filter((location) => filter === 'all' || location.status === filter)
  return (
    <section className="panel" aria-label="Locations">
      <div className="panelHead">
        <div>
          <h2>Locations</h2>
          <p>
            Channels, private channels and group DMs where people mentioned the agent. Each one is a location, and runs as a
            service account: a ragbits account that is not a person. Locations on one service account share its access,
            connections, memory and conversations. A location works once it is enabled — by an operator here, or, where the
            project turned automatic locations on, by its first mention. Slack channel managers cannot enable one; it is a
            ragbits permission.
          </p>
        </div>
      </div>
      <div className="locationFilters" role="tablist" aria-label="Filter locations">
        {FILTERS.map((f) => (
          <button key={f} type="button" role="tab" aria-selected={filter === f} className="locationFilter" onClick={() => setFilter(f)}>
            {FILTER_LABELS[f]} ({count(f)})
          </button>
        ))}
      </div>
      {shown.length === 0 ? (
        <div className="empty">{locations.length === 0 ? 'No location is enabled, and nobody has asked in one yet.' : 'No location matches.'}</div>
      ) : (
        <table className="locationTable">
          <thead>
            <tr>
              <th>Location</th>
              <th>Type</th>
              <th>Status</th>
              <th>Roles</th>
              <th>Connections</th>
              <th>Last asked</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {shown.map((location) => {
              const connected = (location.bindings ?? []).filter((binding) => connectionState(binding) === 'connected').length
              return (
                <tr key={location.id} data-testid={`location-${location.id}`}>
                  <td>
                    <b>{location.label}</b>
                    <small className="mono">{location.id}</small>
                  </td>
                  <td>{location.kind}</td>
                  <td>
                    <span className={`pill locationStatus ${location.status}`}>{location.status}</span>
                  </td>
                  <td>{location.roles.join(', ') || '—'}</td>
                  <td>{connected ? `${connected} connected` : 'None'}</td>
                  <td>
                    {when(fact(location, 'Last asked'))}
                    {fact(location, 'Asked an operator') && <small>{fact(location, 'Asked an operator')} asked an operator</small>}
                  </td>
                  <td>
                    <button type="button" className={location.status === 'requested' ? 'btn primary' : 'btn'} onClick={() => setOpen(location.id)}>
                      {location.status === 'requested' ? 'Review & enable' : 'Open'}
                    </button>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
      {rights.manage ? (
        <form
          className="locationForms"
          onSubmit={(event) => {
            event.preventDefault()
            const id = locationId.trim()
            if (!id) return
            const label = { channel: 'channel', group: 'private channel', mpim: 'group DM' }[kind] ?? 'location'
            setConfirmation({
              title: `Enable ${id}?`,
              intro: `Anyone in this ${label} can use the agent, without a personal ragbits account.`,
              points: [
                "It joins the project's default service account, sharing that account's access, memory and conversations.",
                "It runs as the service account: people's personal connections are never used here.",
                'An existing location is re-enabled on the service account it had.',
              ],
              ok: 'Enable',
              run: async () => {
                const done = await acted(act({ name: 'enable', location: id, arguments: { channel_type: kind } }))
                if (done) setLocationId('')
                return done
              },
            })
          }}
        >
          <label>
            Channel id <input value={locationId} onChange={(event) => setLocationId(event.target.value)} placeholder="C0123456789" />
          </label>
          <select aria-label="Location kind" value={kind} onChange={(event) => setKind(event.target.value)}>
            <option value="channel">Channel</option>
            <option value="group">Private channel</option>
            <option value="mpim">Group DM</option>
          </select>
          <button type="submit" className="btn primary">
            Enable a location
          </button>
        </form>
      ) : (
        <small className="locationNeeds">Enabling a location by id: {NEEDS.manage}.</small>
      )}
      {confirmation && (
        <ConfirmDialog
          key={confirmation.title}
          confirmation={confirmation}
          close={() => setConfirmation((current) => (current === confirmation ? null : current))}
        />
      )}
    </section>
  )
}

// --- one place ----------------------------------------------------------------------------------------

type Tab = 'access' | 'connections' | 'conversations' | 'memory'
const TABS: [Tab, string][] = [
  ['access', 'Access'],
  ['connections', 'Connections'],
  ['conversations', 'Conversations'],
  ['memory', 'Memory'],
]

export function LocationDetail({
  project,
  channelId,
  location,
  rights,
  act,
  back,
}: {
  project: string
  channelId: string
  location: ChannelLocation
  rights: LocationRights
  act: Act
  back: () => void
}) {
  const [tab, setTab] = useState<Tab>('access')
  // Opening a location brings its heading into view and focus: it replaced what was there.
  const heading = useRef<HTMLHeadingElement | null>(null)
  useEffect(() => {
    heading.current?.focus()
    heading.current?.scrollIntoView?.({ block: 'start' })
  }, [location.id])
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const kind = location.kind.toLowerCase()
  const requested = location.status === 'requested'
  const enable = () =>
    setConfirmation(
      location.status === 'disabled'
        ? {
            title: `Re-enable ${location.label}?`,
            intro: `It goes back on ${location.service_account ?? 'its service account'}, unchanged.`,
            points: [`Roles: ${location.roles.join(', ') || 'none'}.`, 'Connections keep their current state.'],
            ok: 'Re-enable',
            run: () => acted(act({ name: 'enable', location: location.id })),
          }
        : {
            title: `Enable ${location.label}?`,
            intro: `Anyone in this ${kind} can use the agent, without a personal ragbits account.`,
            points: [
              "It joins the project's default service account, sharing that account's access, memory and conversations.",
              "It runs as the service account: people's personal connections are never used here.",
              'Assign it to another service account afterwards to keep it apart.',
            ],
            ok: 'Enable',
            run: () => acted(act({ name: 'enable', location: location.id })),
          },
    )
  const disable = () =>
    setConfirmation({
      title: `Disable ${location.label}?`,
      intro: `Use this to pause the agent in this ${kind}.`,
      points: [
        'New mentions and thread replies are refused with an explanation, and buttons posted before resume nothing.',
        'Only this location stops: its service account goes on serving its other locations.',
        'Roles, grants, denies, connections and conversations stay with the service account.',
      ],
      ok: 'Disable',
      danger: true,
      run: () => acted(act({ name: 'disable', location: location.id })),
    })
  return (
    <section className="panel locationDetail" aria-label={`Location ${location.label}`}>
      <button type="button" className="btn locationBack" onClick={back}>
        ← Locations
      </button>
      <div className="panelHead">
        <div>
          <h2 ref={heading} tabIndex={-1}>
            {location.label} <span className={`pill locationStatus ${location.status}`}>{location.status}</span>
          </h2>
          <p>
            A Slack {kind} running as {location.service_account ? <b>{location.service_account}</b> : 'a service account'}.{' '}
            <b>Not a person:</b> no email, no sign-in, nobody logs in as it. Anyone in the {kind} talks to the agent as that
            service account.
          </p>
        </div>
        <div className="locationActions">
          {location.status === 'enabled' ? (
            <button type="button" className="btn" disabled={!rights.manage} onClick={disable}>
              Disable
            </button>
          ) : (
            <button type="button" className="btn primary" disabled={!rights.manage} onClick={enable}>
              {location.status === 'disabled' ? 'Re-enable' : 'Enable'}
            </button>
          )}
          {requested && (
            <button type="button" className="btn" disabled={!rights.manage} onClick={() => void act({ name: 'dismiss', location: location.id })}>
              Dismiss
            </button>
          )}
          {!rights.manage && <small className="locationNeeds">{NEEDS.manage}</small>}
        </div>
      </div>
      {location.status === 'disabled' && (
        <p className="locationNote">
          {location.service_account_disabled
            ? `Disabled: the service account ${location.service_account} is stopped, for all of its locations.`
            : 'Disabled.'}{' '}
          People who mention the agent in {location.label} are told it is turned off here. What the service account holds is
          kept and comes back when you re-enable it.
        </p>
      )}
      {requested && (
        <p className="locationNote">
          Requested by a mention in {location.label}. The agent refuses there until it is enabled. Enabling assigns it to the
          project's default service account.
        </p>
      )}
      <dl className="channelFacts">
        {location.facts
          .filter((entry) => entry.value !== null)
          .map((entry) => (
            <div key={entry.label}>
              <dt>{entry.label}</dt>
              <dd>
                {entry.value}
                {entry.help && <small>{entry.help}</small>}
              </dd>
            </div>
          ))}
      </dl>
      {!requested && (
        <>
          <div className="locationTabs" role="tablist" aria-label="Location">
            {TABS.map(([id, label]) => (
              <button key={id} type="button" role="tab" aria-selected={tab === id} className="locationFilter" onClick={() => setTab(id)}>
                {label}
              </button>
            ))}
          </div>
          {tab === 'access' && <AccessTab location={location} rights={rights} act={act} />}
          {tab === 'connections' && (
            <ConnectionsTab location={location} rights={rights} act={act} confirm={setConfirmation} toAccess={() => setTab('access')} />
          )}
          {tab === 'conversations' && <ConversationsTab project={project} channelId={channelId} location={location} rights={rights} />}
          {tab === 'memory' && (
            <MemoryTab project={project} channelId={channelId} location={location} rights={rights} confirm={setConfirmation} />
          )}
        </>
      )}
      {confirmation && (
        <ConfirmDialog
          key={confirmation.title}
          confirmation={confirmation}
          // Only its own: an action that finishes after another dialog opened must not close that one.
          close={() => setConfirmation((current) => (current === confirmation ? null : current))}
        />
      )}
    </section>
  )
}

// --- Access --------------------------------------------------------------------------------------------

const same = (a: readonly string[], b: readonly string[]) => JSON.stringify([...new Set(a)].sort()) === JSON.stringify([...new Set(b)].sort())

function ScopeList({
  title,
  field,
  stored,
  allowed,
  note,
  act,
  locationId,
  saved,
  onSaved,
}: {
  title: string
  field: 'direct_scopes' | 'denied_scopes'
  stored: string[]
  allowed: boolean
  note?: string
  act: Act
  locationId: string
  saved: string
  onSaved: (message: string) => void
}) {
  const [draft, setDraft] = useState(stored)
  const [adding, setAdding] = useState('')
  const dirty = !same(draft, stored)
  const other = field === 'direct_scopes' ? 'Roles and denies unchanged.' : 'Roles and grants unchanged.'
  return (
    <fieldset className="locationAccessPart" aria-label={title}>
      <legend>{title}</legend>
      {note && <small>{note}</small>}
      <div className="locationChips">
        {draft.length === 0 && <small>None</small>}
        {draft.map((scope) => (
          <span className="locationChip" key={scope}>
            {scope}
            {allowed && (
              <button type="button" aria-label={`Remove ${scope}`} onClick={() => setDraft(draft.filter((held) => held !== scope))}>
                ×
              </button>
            )}
          </span>
        ))}
      </div>
      {allowed ? (
        <div className="locationForms">
          <input aria-label={`Add to ${title}`} value={adding} onChange={(event) => setAdding(event.target.value)} placeholder="scope:name" />
          <button
            type="button"
            className="btn"
            disabled={!adding.trim() || draft.includes(adding.trim())}
            onClick={() => {
              setDraft([...draft, adding.trim()].sort())
              setAdding('')
            }}
          >
            Add
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={!dirty}
            onClick={async () => {
              onSaved('')
              const result = await act({ name: 'set_access', location: locationId, arguments: { [field]: draft } })
              if (result) onSaved(`${title} saved. ${other}`)
            }}
          >
            Save {title.toLowerCase()}
          </button>
        </div>
      ) : (
        <small className="locationNeeds">{NEEDS.scopes}</small>
      )}
      <small>{dirty ? 'Unsaved. Saving this leaves the other sections untouched.' : saved}</small>
    </fieldset>
  )
}

function RolesEditor({
  location,
  rights,
  act,
  saved,
  onSaved,
}: {
  location: ChannelLocation
  rights: LocationRights
  act: Act
  saved: string
  onSaved: (message: string) => void
}) {
  const offered = [...new Set([...(location.assignable_roles ?? []), ...location.roles])].sort()
  const [roles, setRoles] = useState(location.roles)
  const dirty = !same(roles, location.roles)
  return (
    <fieldset className="locationAccessPart" aria-label="Roles">
      <legend>Roles</legend>
      <div className="locationRoles">
        {offered.length === 0 && <small>This project lists no roles to choose from.</small>}
        {offered.map((role) => (
          <label key={role}>
            <input
              type="checkbox"
              disabled={!rights.roles}
              checked={roles.includes(role)}
              onChange={(event) =>
                setRoles((current) => (event.target.checked ? [...current, role].sort() : current.filter((held) => held !== role)))
              }
            />{' '}
            {role}
          </label>
        ))}
      </div>
      {rights.roles ? (
        <button
          type="button"
          className="btn primary"
          disabled={!dirty}
          onClick={async () => {
            onSaved('')
            const result = await act({ name: 'set_access', location: location.id, arguments: { roles } })
            if (result) onSaved('Roles saved. Grants and denies unchanged.')
          }}
        >
          Save roles
        </button>
      ) : (
        <small className="locationNeeds">{NEEDS.roles}</small>
      )}
      <small>{dirty ? 'Unsaved. Saving this leaves the other sections untouched.' : saved}</small>
    </fieldset>
  )
}

function ServiceAccountEditor({ location, rights, act }: { location: ChannelLocation; rights: LocationRights; act: Act }) {
  const current = location.service_account ?? ''
  const [name, setName] = useState(current)
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const others = location.shared_with ?? []
  const stopped = Boolean(location.service_account_disabled)
  return (
    <fieldset className="locationAccessPart" aria-label="Service account">
      <legend>Service account</legend>
      <small>
        {others.length > 0
          ? `Shared with ${others.join(', ')}: changes here apply there too, and they share its memory and conversations.`
          : 'No other location uses this account.'}
      </small>
      <label>
        Assigned to{' '}
        <input
          list="locationServiceAccounts"
          value={name}
          disabled={!rights.roles}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <datalist id="locationServiceAccounts">
        {(location.service_accounts ?? []).map((account) => (
          <option key={account} value={account} />
        ))}
      </datalist>
      {rights.roles ? (
        <button
          type="button"
          className="btn primary"
          disabled={!name.trim() || name.trim() === current}
          onClick={() =>
            setConfirmation({
              title: `Assign ${location.label} to ${name.trim()}?`,
              intro: 'Everyone there gets what that account holds, including its memory and conversations.',
              points: [
                'An account that does not exist yet is created with the default role.',
                `Threads here start over as new conversations; what ${current} holds stays with it.`,
              ],
              ok: 'Assign',
              run: () => acted(act({ name: 'assign', location: location.id, arguments: { service_account: name.trim() } })),
            })
          }
        >
          Assign
        </button>
      ) : (
        <small className="locationNeeds">{NEEDS.roles}</small>
      )}
      <button
        type="button"
        className="btn"
        disabled={!rights.manage}
        onClick={() =>
          setConfirmation({
            title: `${stopped ? 'Restart' : 'Stop'} ${current}?`,
            intro: stopped ? 'All of its locations answer again.' : 'Every location on this account stops answering.',
            points: stopped
              ? ['What it holds comes back unchanged.']
              : ['Consents begun for it are cancelled.', 'What it holds is kept.'],
            ok: stopped ? 'Restart' : 'Stop',
            danger: !stopped,
            run: () =>
              acted(act({ name: stopped ? 'enable_service_account' : 'disable_service_account', location: location.id })),
          })
        }
      >
        {stopped ? 'Restart service account' : 'Stop service account'}
      </button>
      {confirmation && <ConfirmDialog confirmation={confirmation} close={() => setConfirmation(null)} />}
    </fieldset>
  )
}

function AccessTab({ location, rights, act }: { location: ChannelLocation; rights: LocationRights; act: Act }) {
  // What each part last saved, kept here: the part itself reopens on the stored value after its save.
  const [saved, setSaved] = useState<Record<string, string>>({})
  const note = (part: string) => (message: string) => setSaved((current) => ({ ...current, [part]: message }))
  if (location.direct_scopes === undefined)
    return <p className="locationNote">This project is older than the access editor — change this location's access after upgrading it.</p>
  // Each part reopens on what is stored when — and only when — its own stored value changes, so saving
  // one never discards an unsaved edit of another.
  return (
    <div className="locationAccess">
      {location.service_account && (
        <ServiceAccountEditor key={location.service_account} location={location} rights={rights} act={act} />
      )}
      <RolesEditor
        key={JSON.stringify([location.roles, location.assignable_roles])}
        location={location}
        rights={rights}
        act={act}
        saved={saved.roles ?? ''}
        onSaved={note('roles')}
      />
      {location.direct_scopes === null ? (
        <p className="locationNote">This project records no direct scopes — give the location a role instead.</p>
      ) : (
        <>
          <ScopeList key={JSON.stringify(location.direct_scopes)} title="Direct grants" field="direct_scopes" stored={location.direct_scopes} allowed={rights.scopes} act={act} locationId={location.id} saved={saved.grants ?? ''} onSaved={note('grants')} />
          <ScopeList
            key={JSON.stringify(location.denied_scopes)}
            title="Denies"
            field="denied_scopes"
            stored={location.denied_scopes ?? []}
            allowed={rights.scopes}
            note="A deny overrides any role or grant."
            act={act}
            locationId={location.id}
            saved={saved.denies ?? ''}
            onSaved={note('denies')}
          />
        </>
      )}
      <section className="locationAccessPart" aria-label="Effective permissions">
        <h3>Effective permissions</h3>
        <small>Read-only · from the saved roles and grants, minus denies, as the project's scope source says.</small>
        {(location.provenance ?? []).length === 0 && location.scopes.length === 0 ? (
          <p className="locationNote">No gated permissions. The agent can chat here but cannot use gated tools or connections.</p>
        ) : (
          <table className="locationTable" data-testid="effective">
            <tbody>
              {(location.provenance ?? location.scopes.map((scope) => ({ scope, sources: null, denied: false, effective: true }))).map((row) => (
                <tr key={row.scope}>
                  <td className="mono">{row.scope}</td>
                  <td>
                    {row.sources === null
                      ? 'Source unknown — the scope source does not say'
                      : row.denied
                        ? `Denied · overrides ${row.sources.join(', ') || 'nothing granted'}`
                        : row.sources.join(', ')}
                  </td>
                  <td className={row.effective ? 'locationAllowed' : 'locationDenied'}>{row.effective ? 'Allowed' : 'Denied'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  )
}

// --- Connections ----------------------------------------------------------------------------------------

const SHARED = (binding: LocationBinding) => binding.credential === 'shared'

function explain(binding: LocationBinding, state: ConnectionState, location: ChannelLocation): string {
  const scope = binding.required_scope ?? 'its permission'
  switch (state) {
    case 'missing_permission':
      return `${location.label} does not hold ${scope}${(location.denied_scopes ?? []).includes(scope) ? ' (it is explicitly denied)' : ''}. Add it through a role or a direct grant first.`
    case 'not_configured':
      return "Bound, but the project's shared credential for it is not set up, so the agent cannot use it."
    case 'unknown':
      return 'Bound. Whether its credential is set up cannot be told without asking its provider, which ragbits does not do for a listing.'
    case 'unavailable':
      return `Bound, but its credential could not be resolved or refreshed on the last turn that tried (${when(binding.last_credential?.at)}). The binding is intact.`
    case 'connected':
      return SHARED(binding)
        ? `Bound to ${binding.choices?.find((option) => option.id === binding.choice)?.label ?? "the project's shared credential"}, which other locations may use too. Whether the provider answers is not checked.`
        : `Authorized for ${location.label} only. Whether the provider answers is not checked.`
    case 'pending':
      return `Waiting for an operator to finish consent with the provider (until ${when(binding.pending_until)}). Nothing is usable until it completes.`
    case 'revoked':
      return `${binding.last_event?.event === 'unbound' ? 'Unbound' : 'Revoked'} ${when(binding.last_event?.at)}${binding.last_event?.by ? ` by ${binding.last_event.by}` : ''}. Pending consent and refresh work were cancelled, so nothing can restore it silently.`
    default:
      return `The permission is in place, but no credential is ${SHARED(binding) ? 'bound to' : 'authorized for'} this location, so the agent cannot use it.`
  }
}

function ConnectionsTab({
  location,
  rights,
  act,
  confirm,
  toAccess,
}: {
  location: ChannelLocation
  rights: LocationRights
  act: Act
  confirm: (confirmation: Confirmation) => void
  toAccess: () => void
}) {
  const [checking, setChecking] = useState('')
  // The consent page's link stays on screen: a popup opened after the request returns may be blocked.
  const [consent, setConsent] = useState<{ connection: string; url: string } | null>(null)
  const bindings = location.bindings ?? []
  const bindAccount = async (binding: LocationBinding) => {
    const result = await act({ name: 'bind_connection', location: location.id, arguments: { connection: binding.connection } })
    const url = result?.authorize_url
    if (typeof url !== 'string') return
    setConsent({ connection: binding.connection, url })
    window.open(url, '_blank', 'noopener')
  }
  const bindShared = (binding: LocationBinding) => {
    const choices = binding.choices ?? []
    confirm({
      title: `${binding.bound ? 'Switch' : 'Bind'} ${binding.name} ${binding.bound ? 'for' : 'to'} ${location.label}`,
      intro: choices.length
        ? 'Choose a shared credential. Binding gives this location, and only this location, use of it here. Only shared credentials are listed; personal connections, including people\'s Slack connections, can never be bound to a location.'
        : `Binds the project's shared ${binding.name} credential to this location, and only this location. Personal connections, including people's Slack connections, can never be bound to a location.`,
      points: [
        `Everyone in ${location.label} can use it through the agent, linked or not.`,
        binding.bound ? 'What was observed of the credential bound before is not carried over.' : 'Other locations are unaffected until they get their own binding.',
      ],
      ok: binding.bound ? 'Switch credential' : 'Bind credential',
      choices: choices.length
        ? choices.map((option) => ({
            id: option.id,
            label: option.label,
            note:
              option.id === binding.choice
                ? 'Bound now'
                : option.configured === false
                  ? 'Not set up on this server'
                  : option.configured === null
                    ? 'Whether it is set up is not known'
                    : undefined,
            disabled: option.configured === false || option.id === binding.choice,
          }))
        : undefined,
      run: (credential) =>
        acted(
          act({
            name: 'bind_connection',
            location: location.id,
            arguments: credential ? { connection: binding.connection, credential } : { connection: binding.connection },
          }),
        ),
    })
  }
  const unbind = (binding: LocationBinding) =>
    confirm(
      SHARED(binding)
        ? {
            title: `Unbind ${binding.name} from ${location.label}?`,
            intro: 'The shared credential itself is not deleted.',
            points: [`${location.label} loses ${binding.name} from its next turn.`, 'Other locations bound to this credential keep working.', 'Refresh work for this binding is fenced off.'],
            ok: 'Unbind',
            danger: true,
            run: () => acted(act({ name: 'unbind_connection', location: location.id, arguments: { connection: binding.connection } })),
          }
        : {
            title: `Revoke ${binding.name} for ${location.label}?`,
            intro: 'This removes the authorization made specifically for this location.',
            points: [
              `${location.label} loses ${binding.name} from its next turn.`,
              'Pending consent and token refreshes are invalidated, so an old operation cannot restore access.',
              'To use it again, an operator authorizes it again.',
            ],
            ok: 'Revoke',
            danger: true,
            run: () => acted(act({ name: 'unbind_connection', location: location.id, arguments: { connection: binding.connection } })),
          },
    )
  const cancel = (binding: LocationBinding) =>
    confirm({
      title: `Cancel the authorization of ${binding.name}?`,
      intro: 'The consent link already opened stops working.',
      points: ['Its callback, if it arrives later, keeps nothing.', 'Authorize again whenever you are ready.'],
      ok: 'Cancel authorization',
      danger: true,
      run: () => acted(act({ name: 'cancel_consent', location: location.id, arguments: { connection: binding.connection } })),
    })
  return (
    <div className="locationConnections">
      <p className="locationNote">
        Each connection needs two things: the permission (from Access) and a credential bound to this location. Personal
        connections never show up here, and a person's Slack connection can never become a location's.
      </p>
      {bindings.length === 0 && <div className="empty">This project declares no connection a location can hold.</div>}
      {bindings.map((binding) => {
        const state = connectionState(binding)
        const enabled = location.status === 'enabled'
        const button = (label: string, run: () => void, primary = false) => (
          <button type="button" className={primary ? 'btn primary' : 'btn'} disabled={!rights.manage || !enabled} onClick={run}>
            {label}
          </button>
        )
        return (
          <div className="locationConnection" key={binding.connection} data-testid={`connection-${binding.connection}`}>
            <div>
              <b>{binding.name}</b> <span className={`pill locationState ${state}`}>{STATE_LABELS[state]}</span>
              <small>
                {SHARED(binding) ? 'Shared credential, explicit binding' : 'Per-location authorization'}
                {binding.required_scope && <> · needs {binding.required_scope}</>}
              </small>
              <small>{explain(binding, state, location)}</small>
            </div>
            <div className="locationActions">
              {state === 'missing_permission' && (
                <button type="button" className="btn" onClick={toAccess}>
                  Go to Access
                </button>
              )}
              {(state === 'unbound' || state === 'revoked') &&
                (SHARED(binding)
                  ? button(state === 'revoked' ? 'Bind again' : 'Bind credential', () => bindShared(binding), true)
                  : button(state === 'revoked' ? 'Authorize again' : `Authorize for ${location.label}`, () => void bindAccount(binding), true))}
              {state === 'pending' && button('Cancel authorization', () => cancel(binding))}
              {(state === 'connected' || state === 'unavailable' || state === 'not_configured' || state === 'unknown') &&
                SHARED(binding) &&
                (binding.choices?.length ?? 0) > 1 &&
                button('Switch credential', () => bindShared(binding))}
              {(state === 'connected' || state === 'unavailable' || state === 'not_configured' || state === 'unknown') &&
                button(SHARED(binding) ? 'Unbind' : 'Revoke', () => unbind(binding))}
              <button type="button" className="btn" onClick={() => setChecking(checking === binding.connection ? '' : binding.connection)}>
                Access check
              </button>
              {!rights.manage && <small className="locationNeeds">{NEEDS.manage}</small>}
              {rights.manage && !enabled && <small className="locationNeeds">Enable the location first</small>}
            </div>
            {consent?.connection === binding.connection && (
              <p className="locationNote locationConsent">
                Finish the consent with the account this location should use:{' '}
                <a href={consent.url} target="_blank" rel="noreferrer noopener">
                  open the provider's consent page
                </a>
                . It expires in a few minutes; cancel it here if it should not complete.
              </p>
            )}
            {checking === binding.connection && <AccessCheck location={location} binding={binding} state={state} />}
          </div>
        )
      })}
    </div>
  )
}

type Mark = 'ok' | 'bad' | 'skip' | 'wait'

function AccessCheck({ location, binding, state }: { location: ChannelLocation; binding: LocationBinding; state: ConnectionState }) {
  const enabled = location.status === 'enabled'
  const scope = binding.required_scope
  const row = scope ? (location.provenance ?? []).find((entry) => entry.scope === scope) : undefined
  const permitted = binding.authorized
  const credential: [Mark, string] = !permitted
    ? ['skip', 'Skipped until the permission is fixed.']
    : state === 'pending'
      ? ['wait', 'Authorization pending.']
      : state === 'connected' || state === 'unavailable'
        ? ['ok', 'Present.']
        : state === 'unknown'
          ? ['skip', 'Bound; whether it is set up is not known without asking its provider.']
        : state === 'not_configured'
          ? ['bad', "Bound, but the project's shared credential is not set up."]
          : state === 'revoked'
            ? ['bad', 'Revoked. Needs a new binding.']
            : ['bad', 'None bound or authorized.']
  const observed = binding.last_credential
  const call = binding.last_call
  const checks: { title: string; detail: string; mark: Mark }[] = [
    { title: 'Location is enabled', detail: enabled ? `${location.label} accepts mentions.` : `${location.label} is ${location.status}. Nothing runs here.`, mark: enabled ? 'ok' : 'bad' },
    {
      title: scope ? `Has ${scope}` : 'Needs no permission',
      detail: !scope
        ? 'This connection is not gated.'
        : permitted
          ? `From ${row?.sources?.join(', ') || 'its effective permissions'}.`
          : row?.denied
            ? 'Explicitly denied, and the deny wins.'
            : 'Not granted by any role or direct grant.',
      mark: permitted ? 'ok' : 'bad',
    },
    { title: 'Credential for this location', detail: credential[1], mark: credential[0] },
    {
      title: 'Last turn that used it',
      detail: observed
        ? `${observed.outcome === 'resolved' ? 'The credential resolved' : 'The credential could not be resolved or refreshed'} (${when(observed.at)})${
            call ? `; last tool call ${call.outcome === 'answered' ? 'answered' : `raised ${call.error ?? 'an error'}`} (${when(call.at)})` : ''
          }.`
        : 'Not observed since this credential was bound.',
      mark: observed ? (observed.outcome === 'resolved' ? 'ok' : 'bad') : 'skip',
    },
    { title: 'Provider reachable', detail: 'Unknown — ragbits does not probe providers; a tool call can fail before it reaches one.', mark: 'skip' },
  ]
  const verdicts: Record<ConnectionState, [string, string]> = {
    missing_permission: [
      'Not usable: the permission is missing.',
      row?.denied ? 'An operator with Manage project scopes, to remove the deny.' : 'An operator with Manage project users (role) or Manage project scopes (grant).',
    ],
    unbound: ['Not usable: no credential.', 'An operator with Manage channel locations.'],
    pending: ['Not usable yet: consent is not finished.', 'The operator who started the authorization, or anyone with Manage channel locations to cancel it.'],
    connected: [enabled ? 'Usable here, as far as ragbits can tell.' : 'Usable once the location is enabled.', 'An operator with Manage channel locations can unbind or revoke.'],
    unknown: ['Unknown: bound, but whether its credential is set up is not known here.', 'Whoever configures the project\'s connections can tell; the last turn that used it is shown above.'],
    unavailable: ['Not usable right now: the credential did not resolve.', 'An operator with Manage channel locations can authorize it again; check the provider too.'],
    not_configured: ['Not usable: the shared credential is not set up.', "Whoever configures the project's connections."],
    revoked: ['Not usable: revoked.', 'An operator with Manage channel locations can bind it again.'],
  }
  const [verdict, who] = verdicts[state]
  const marks: Record<Mark, string> = { ok: 'OK', bad: '!', skip: '–', wait: '…' }
  return (
    <section className="locationCheck" aria-label={`Access check for ${binding.name}`}>
      <h3>
        Can the agent use {binding.name} in {location.label}?
      </h3>
      <ol>
        {checks.map((check) => (
          <li key={check.title} className={`locationCheckStep ${check.mark}`}>
            <span aria-hidden="true">{marks[check.mark]}</span>
            <div>
              <b>{check.title}</b>
              <small>{check.detail}</small>
            </div>
          </li>
        ))}
      </ol>
      <p>
        <b>Verdict:</b> {verdict}
      </p>
      <p>
        <b>Who can fix it:</b> {who}
      </p>
    </section>
  )
}

// --- Conversations -----------------------------------------------------------------------------------

function ConversationsTab({ project, channelId, location, rights }: { project: string; channelId: string; location: ChannelLocation; rights: LocationRights }) {
  const [page, setPage] = useState<LocationConversationPage | null>(null)
  const [offset, setOffset] = useState(0)
  const [error, setError] = useState('')
  useEffect(() => {
    if (!rights.conversations) return
    let live = true
    setError('')
    locationConversations(project, channelId, location.id, { offset, limit: PAGE })
      .then((answer) => live && setPage(answer))
      .catch((cause) => live && setError(cause instanceof Error ? cause.message : String(cause)))
    return () => {
      live = false
    }
  }, [project, channelId, location.id, offset, rights.conversations])
  if (!rights.conversations) return <p className="locationNeeds">{NEEDS.conversations} to list this location's conversations.</p>
  return (
    <div>
      <p className="locationNote">
        Threads in {location.label} belong to the location, not to whoever started them, and do not appear in participants' personal
        web history. Open one to read it, read-only.
      </p>
      {error && <p role="alert" className="error">{error}</p>}
      {page === null && !error && <div className="empty">Loading…</div>}
      {page !== null && page.conversations.length === 0 && <div className="empty">No conversation in this location yet.</div>}
      {page !== null && page.conversations.length > 0 && (
        <table className="locationTable">
          <thead>
            <tr>
              <th>Thread</th>
              <th>Started by</th>
              <th>Speakers</th>
              <th>Turns</th>
              <th>Last turn</th>
            </tr>
          </thead>
          <tbody>
            {page.conversations.map((row) => (
              <tr key={row.conversation_id}>
                <td>
                  <a href={conversationHref({ agent: project, tenantId: page.tenant_id, conversationId: row.conversation_id })}>
                    {row.title || row.conversation_id}
                  </a>
                </td>
                <td>{row.started_by ?? '—'}</td>
                <td>
                  {row.speakers.join(', ') || '—'}
                  {row.more_speakers > 0 && ` +${row.more_speakers}`}
                </td>
                <td>{row.turns}</td>
                <td>{when(row.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {page !== null && page.total > PAGE && (
        <div className="locationForms">
          <button type="button" className="btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
            Newer
          </button>
          <small>
            {offset + 1}–{Math.min(offset + PAGE, page.total)} of {page.total}
          </small>
          <button type="button" className="btn" disabled={offset + PAGE >= page.total} onClick={() => setOffset(offset + PAGE)}>
            Older
          </button>
        </div>
      )}
    </div>
  )
}

// --- Memory ---------------------------------------------------------------------------------------------

function MemoryTab({
  project,
  channelId,
  location,
  rights,
  confirm,
}: {
  project: string
  channelId: string
  location: ChannelLocation
  rights: LocationRights
  confirm: (confirmation: Confirmation) => void
}) {
  const [page, setPage] = useState<LocationMemoryPage | null>(null)
  const [offset, setOffset] = useState(0)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const load = useCallback(async () => {
    setError('')
    try {
      setPage(await locationMemory(project, channelId, location.id, { offset, limit: PAGE, search: query }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [project, channelId, location.id, offset, query])
  useEffect(() => {
    if (rights.memoryRead) void load()
  }, [load, rights.memoryRead])
  if (!rights.memoryRead) return <p className="locationNeeds">{NEEDS.memoryRead} to browse what this location remembers.</p>
  const forget = (id: string, content: string) =>
    confirm({
      title: 'Forget this memory?',
      intro: `“${content}”`,
      points: [`The agent no longer recalls it in ${location.label}.`, 'This cannot be undone; nothing anyone said in a thread is changed.'],
      ok: 'Forget',
      danger: true,
      // A refusal throws: the dialog keeps it, and stays to retry. Only a forget that happened reloads.
      run: async () => {
        await forgetLocationMemory(project, channelId, location.id, id)
        setNotice('Forgotten.')
        await load()
        return true
      },
    })
  return (
    <div>
      <p className="locationNote">
        What {location.label} remembers, from its own conversations. Personal memory is never shown or imported here.
      </p>
      <form
        className="locationForms"
        onSubmit={(event) => {
          event.preventDefault()
          setOffset(0)
          setQuery(search)
        }}
      >
        <input aria-label="Search memory" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search" />
        <button type="submit" className="btn">
          Search
        </button>
      </form>
      {error && <p role="alert" className="error">{error}</p>}
      {notice && <p className="locationNote">{notice}</p>}
      {page === null && !error && <div className="empty">Loading…</div>}
      {page !== null && !page.available && <div className="empty">{page.reason}</div>}
      {page !== null && page.available && page.entries.length === 0 && (
        <div className="empty">{query ? 'No memory matches.' : 'This location remembers nothing yet.'}</div>
      )}
      {page !== null && page.available && page.entries.length > 0 && (
        <ul className="locationMemory">
          {page.entries.map((entry) => (
            <li key={entry.id} data-testid={`memory-${entry.id}`}>
              <div>
                <span>{entry.content}</span>
                <small>
                  {entry.type} · saved {when(entry.created_at)} · last used {when(entry.last_used_at)}
                  {entry.inactive && ' · inactive'}
                </small>
              </div>
              {rights.memoryManage ? (
                <button type="button" className="btn" onClick={() => forget(entry.id, entry.content)}>
                  Forget
                </button>
              ) : (
                <small className="locationNeeds">{NEEDS.memoryManage}</small>
              )}
            </li>
          ))}
        </ul>
      )}
      {page !== null && page.available && page.total > PAGE && (
        <div className="locationForms">
          <button type="button" className="btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
            Newer
          </button>
          <small>
            {offset + 1}–{Math.min(offset + PAGE, page.total)} of {page.total}
          </small>
          <button type="button" className="btn" disabled={offset + PAGE >= page.total} onClick={() => setOffset(offset + PAGE)}>
            Older
          </button>
        </div>
      )}
    </div>
  )
}
