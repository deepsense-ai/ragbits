/**
 * A channel's shared places (ADR 0198): the list an operator filters — requested, enabled, disabled —
 * and one place's detail: who it is, whether it is on, and four tabs — Access, Connections,
 * Conversations, Memory.
 *
 * Every control names the console permission it needs when the operator lacks it, and the launcher
 * refuses the same action without it either way. Each access part — roles, direct grants, denies —
 * saves on its own, naming only that part (ADR 0204). Enable, disable, unbind, revoke, cancelling a
 * consent and forgetting a memory each say what follows before they are confirmed.
 *
 * What a place's connection is in is the project's answer (ADR 0210): a lifecycle state, the
 * operator's last decision, and what the place's own turns last observed — never a claim that the
 * provider is healthy, which nothing here knows. Conversations and memory are read for this one
 * place from the project, behind their own permissions (ADR 0209); nothing is loaded for everyone
 * and filtered here.
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { useDialogFocus } from '../console/useDialogFocus'
import { conversationHref } from '../conversation/conversationState'
import {
  STATE_LABELS,
  connectionState,
  forgetPlaceMemory,
  placeConversations,
  placeMemory,
  type ChannelActionRequest,
  type ChannelPlace,
  type ConnectionState,
  type ConsoleChannel,
  type PlaceBinding,
  type PlaceConversationPage,
  type PlaceMemoryPage,
} from './api'

/** What the operator may do here; each `false` is said beside the control it disables. */
export interface PlaceRights {
  manage: boolean
  roles: boolean
  scopes: boolean
  conversations: boolean
  memoryRead: boolean
  memoryManage: boolean
}

type Act = (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>

const NEEDS = {
  manage: 'Needs Manage channel places',
  roles: 'Needs Manage project users',
  scopes: 'Needs Manage project scopes',
  conversations: 'Needs Read conversations',
  memoryRead: 'Needs Read place memory',
  memoryManage: 'Needs Forget place memory',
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

function fact(place: ChannelPlace, label: string): string | null {
  return place.facts.find((entry) => entry.label === label)?.value ?? null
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
    <div className="backdrop placeBackdrop" onClick={() => !busy && close()} onKeyDown={(event) => event.key === 'Escape' && !busy && close()}>
      <section
        ref={focus}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={confirmation.title}
        className="placeDialog"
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
          <fieldset className="placeChoices" aria-label="Credential">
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
        <div className="placeDialogActions">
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

/** The places list; opening one is the caller's — the place's detail takes the channel's whole pane. */
export function PlacesPanel({
  channel,
  rights,
  act,
  open,
}: {
  channel: ConsoleChannel
  rights: PlaceRights
  act: Act
  open: (placeId: string) => void
}) {
  const places = channel.places ?? []
  const [filter, setFilter] = useState<Filter>('all')
  const [placeId, setPlaceId] = useState('')
  const [kind, setKind] = useState('channel')
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const setOpen = open
  const count = (f: Filter) => places.filter((place) => f === 'all' || place.status === f).length
  const shown = places.filter((place) => filter === 'all' || place.status === filter)
  return (
    <section className="panel" aria-label="Places">
      <div className="panelHead">
        <div>
          <h2>Places</h2>
          <p>
            Channels, private channels and group DMs where people mentioned the agent. Each one is a place: a ragbits
            account of its own, not a person. A place works once it is enabled — by an operator here, or, where the
            project turned automatic places on, by its first mention. Slack channel managers cannot enable one; it is a
            ragbits permission.
          </p>
        </div>
      </div>
      <div className="placeFilters" role="tablist" aria-label="Filter places">
        {FILTERS.map((f) => (
          <button key={f} type="button" role="tab" aria-selected={filter === f} className="placeFilter" onClick={() => setFilter(f)}>
            {FILTER_LABELS[f]} ({count(f)})
          </button>
        ))}
      </div>
      {shown.length === 0 ? (
        <div className="empty">{places.length === 0 ? 'No place is enabled, and nobody has asked in one yet.' : 'No place matches.'}</div>
      ) : (
        <table className="placeTable">
          <thead>
            <tr>
              <th>Place</th>
              <th>Type</th>
              <th>Status</th>
              <th>Roles</th>
              <th>Connections</th>
              <th>Last asked</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {shown.map((place) => {
              const connected = (place.bindings ?? []).filter((binding) => connectionState(binding) === 'connected').length
              return (
                <tr key={place.id} data-testid={`place-${place.id}`}>
                  <td>
                    <b>{place.label}</b>
                    <small className="mono">{place.id}</small>
                  </td>
                  <td>{place.kind}</td>
                  <td>
                    <span className={`pill placeStatus ${place.status}`}>{place.status}</span>
                  </td>
                  <td>{place.roles.join(', ') || '—'}</td>
                  <td>{connected ? `${connected} connected` : 'None'}</td>
                  <td>
                    {when(fact(place, 'Last asked'))}
                    {fact(place, 'Asked an operator') && <small>{fact(place, 'Asked an operator')} asked an operator</small>}
                  </td>
                  <td>
                    <button type="button" className={place.status === 'requested' ? 'btn primary' : 'btn'} onClick={() => setOpen(place.id)}>
                      {place.status === 'requested' ? 'Review & enable' : 'Open'}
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
          className="placeForms"
          onSubmit={(event) => {
            event.preventDefault()
            const id = placeId.trim()
            if (!id) return
            const label = { channel: 'channel', group: 'private channel', mpim: 'group DM' }[kind] ?? 'place'
            setConfirmation({
              title: `Enable ${id}?`,
              intro: `Anyone in this ${label} can use the agent, without a personal ragbits account.`,
              points: [
                "It starts with the project's default place role and nothing else.",
                "It runs as the place: people's personal connections are never used here.",
                'An existing place is re-enabled with the access it had.',
              ],
              ok: 'Enable',
              run: async () => {
                const done = await acted(act({ name: 'enable', place: id, arguments: { channel_type: kind } }))
                if (done) setPlaceId('')
                return done
              },
            })
          }}
        >
          <label>
            Channel id <input value={placeId} onChange={(event) => setPlaceId(event.target.value)} placeholder="C0123456789" />
          </label>
          <select aria-label="Place kind" value={kind} onChange={(event) => setKind(event.target.value)}>
            <option value="channel">Channel</option>
            <option value="group">Private channel</option>
            <option value="mpim">Group DM</option>
          </select>
          <button type="submit" className="btn primary">
            Enable a place
          </button>
        </form>
      ) : (
        <small className="placeNeeds">Enabling a place by id: {NEEDS.manage}.</small>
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

export function PlaceDetail({
  project,
  channelId,
  place,
  rights,
  act,
  back,
}: {
  project: string
  channelId: string
  place: ChannelPlace
  rights: PlaceRights
  act: Act
  back: () => void
}) {
  const [tab, setTab] = useState<Tab>('access')
  // Opening a place brings its heading into view and focus: it replaced what was there.
  const heading = useRef<HTMLHeadingElement | null>(null)
  useEffect(() => {
    heading.current?.focus()
    heading.current?.scrollIntoView?.({ block: 'start' })
  }, [place.id])
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const kind = place.kind.toLowerCase()
  const requested = place.status === 'requested'
  const enable = () =>
    setConfirmation(
      place.status === 'disabled'
        ? {
            title: `Re-enable ${place.label}?`,
            intro: 'Its previous access comes back unchanged.',
            points: [`Roles: ${place.roles.join(', ') || 'none'}.`, 'Connections keep their current state.'],
            ok: 'Re-enable',
            run: () => acted(act({ name: 'enable', place: place.id })),
          }
        : {
            title: `Enable ${place.label}?`,
            intro: `Anyone in this ${kind} can use the agent, without a personal ragbits account.`,
            points: [
              "It starts with the project's default place role and nothing else.",
              "It runs as the place: people's personal connections are never used here.",
              'Add roles, grants or connections afterwards.',
            ],
            ok: 'Enable',
            run: () => acted(act({ name: 'enable', place: place.id })),
          },
    )
  const disable = () =>
    setConfirmation({
      title: `Disable ${place.label}?`,
      intro: `Use this to pause the agent in this ${kind}.`,
      points: [
        'New mentions and thread replies are refused with an explanation, and buttons posted before resume nothing.',
        'Consents begun for it are cancelled.',
        'Roles, grants, denies, connections and conversations are kept, and come back when it is re-enabled.',
      ],
      ok: 'Disable',
      danger: true,
      run: () => acted(act({ name: 'disable', place: place.id })),
    })
  return (
    <section className="panel placeDetail" aria-label={`Place ${place.label}`}>
      <button type="button" className="btn placeBack" onClick={back}>
        ← Places
      </button>
      <div className="panelHead">
        <div>
          <h2 ref={heading} tabIndex={-1}>
            {place.label} <span className={`pill placeStatus ${place.status}`}>{place.status}</span>
          </h2>
          <p>
            Place account for a Slack {kind}. <b>Not a person:</b> no email, no sign-in, nobody logs in as it. Anyone in the{' '}
            {kind} talks to the agent as this place.
          </p>
        </div>
        <div className="placeActions">
          {place.status === 'enabled' ? (
            <button type="button" className="btn" disabled={!rights.manage} onClick={disable}>
              Disable
            </button>
          ) : (
            <button type="button" className="btn primary" disabled={!rights.manage} onClick={enable}>
              {place.status === 'disabled' ? 'Re-enable' : 'Enable'}
            </button>
          )}
          {requested && (
            <button type="button" className="btn" disabled={!rights.manage} onClick={() => void act({ name: 'dismiss', place: place.id })}>
              Dismiss
            </button>
          )}
          {!rights.manage && <small className="placeNeeds">{NEEDS.manage}</small>}
        </div>
      </div>
      {place.status === 'disabled' && (
        <p className="placeNote">
          Disabled. People who mention the agent in {place.label} are told it is turned off here. Roles, grants, denies and
          connections are kept and come back when you re-enable it.
        </p>
      )}
      {requested && (
        <p className="placeNote">
          Requested by a mention in {place.label}. The agent refuses there until it is enabled. Enabling assigns the project's
          default place role.
        </p>
      )}
      <dl className="channelFacts">
        {place.facts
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
          <div className="placeTabs" role="tablist" aria-label="Place">
            {TABS.map(([id, label]) => (
              <button key={id} type="button" role="tab" aria-selected={tab === id} className="placeFilter" onClick={() => setTab(id)}>
                {label}
              </button>
            ))}
          </div>
          {tab === 'access' && <AccessTab place={place} rights={rights} act={act} />}
          {tab === 'connections' && (
            <ConnectionsTab place={place} rights={rights} act={act} confirm={setConfirmation} toAccess={() => setTab('access')} />
          )}
          {tab === 'conversations' && <ConversationsTab project={project} channelId={channelId} place={place} rights={rights} />}
          {tab === 'memory' && (
            <MemoryTab project={project} channelId={channelId} place={place} rights={rights} confirm={setConfirmation} />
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
  placeId,
  saved,
  onSaved,
}: {
  title: string
  field: 'direct_scopes' | 'denied_scopes'
  stored: string[]
  allowed: boolean
  note?: string
  act: Act
  placeId: string
  saved: string
  onSaved: (message: string) => void
}) {
  const [draft, setDraft] = useState(stored)
  const [adding, setAdding] = useState('')
  const dirty = !same(draft, stored)
  const other = field === 'direct_scopes' ? 'Roles and denies unchanged.' : 'Roles and grants unchanged.'
  return (
    <fieldset className="placeAccessPart" aria-label={title}>
      <legend>{title}</legend>
      {note && <small>{note}</small>}
      <div className="placeChips">
        {draft.length === 0 && <small>None</small>}
        {draft.map((scope) => (
          <span className="placeChip" key={scope}>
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
        <div className="placeForms">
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
              const result = await act({ name: 'set_access', place: placeId, arguments: { [field]: draft } })
              if (result) onSaved(`${title} saved. ${other}`)
            }}
          >
            Save {title.toLowerCase()}
          </button>
        </div>
      ) : (
        <small className="placeNeeds">{NEEDS.scopes}</small>
      )}
      <small>{dirty ? 'Unsaved. Saving this leaves the other sections untouched.' : saved}</small>
    </fieldset>
  )
}

function RolesEditor({
  place,
  rights,
  act,
  saved,
  onSaved,
}: {
  place: ChannelPlace
  rights: PlaceRights
  act: Act
  saved: string
  onSaved: (message: string) => void
}) {
  const offered = [...new Set([...(place.assignable_roles ?? []), ...place.roles])].sort()
  const [roles, setRoles] = useState(place.roles)
  const dirty = !same(roles, place.roles)
  return (
    <fieldset className="placeAccessPart" aria-label="Roles">
      <legend>Roles</legend>
      <div className="placeRoles">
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
            const result = await act({ name: 'set_access', place: place.id, arguments: { roles } })
            if (result) onSaved('Roles saved. Grants and denies unchanged.')
          }}
        >
          Save roles
        </button>
      ) : (
        <small className="placeNeeds">{NEEDS.roles}</small>
      )}
      <small>{dirty ? 'Unsaved. Saving this leaves the other sections untouched.' : saved}</small>
    </fieldset>
  )
}

function AccessTab({ place, rights, act }: { place: ChannelPlace; rights: PlaceRights; act: Act }) {
  // What each part last saved, kept here: the part itself reopens on the stored value after its save.
  const [saved, setSaved] = useState<Record<string, string>>({})
  const note = (part: string) => (message: string) => setSaved((current) => ({ ...current, [part]: message }))
  if (place.direct_scopes === undefined)
    return <p className="placeNote">This project is older than the access editor — change this place's access after upgrading it.</p>
  // Each part reopens on what is stored when — and only when — its own stored value changes, so saving
  // one never discards an unsaved edit of another.
  return (
    <div className="placeAccess">
      <RolesEditor
        key={JSON.stringify([place.roles, place.assignable_roles])}
        place={place}
        rights={rights}
        act={act}
        saved={saved.roles ?? ''}
        onSaved={note('roles')}
      />
      {place.direct_scopes === null ? (
        <p className="placeNote">This project records no direct scopes — give the place a role instead.</p>
      ) : (
        <>
          <ScopeList key={JSON.stringify(place.direct_scopes)} title="Direct grants" field="direct_scopes" stored={place.direct_scopes} allowed={rights.scopes} act={act} placeId={place.id} saved={saved.grants ?? ''} onSaved={note('grants')} />
          <ScopeList
            key={JSON.stringify(place.denied_scopes)}
            title="Denies"
            field="denied_scopes"
            stored={place.denied_scopes ?? []}
            allowed={rights.scopes}
            note="A deny overrides any role or grant."
            act={act}
            placeId={place.id}
            saved={saved.denies ?? ''}
            onSaved={note('denies')}
          />
        </>
      )}
      <section className="placeAccessPart" aria-label="Effective permissions">
        <h3>Effective permissions</h3>
        <small>Read-only · from the saved roles and grants, minus denies, as the project's scope source says.</small>
        {(place.provenance ?? []).length === 0 && place.scopes.length === 0 ? (
          <p className="placeNote">No gated permissions. The agent can chat here but cannot use gated tools or connections.</p>
        ) : (
          <table className="placeTable" data-testid="effective">
            <tbody>
              {(place.provenance ?? place.scopes.map((scope) => ({ scope, sources: null, denied: false, effective: true }))).map((row) => (
                <tr key={row.scope}>
                  <td className="mono">{row.scope}</td>
                  <td>
                    {row.sources === null
                      ? 'Source unknown — the scope source does not say'
                      : row.denied
                        ? `Denied · overrides ${row.sources.join(', ') || 'nothing granted'}`
                        : row.sources.join(', ')}
                  </td>
                  <td className={row.effective ? 'placeAllowed' : 'placeDenied'}>{row.effective ? 'Allowed' : 'Denied'}</td>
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

const SHARED = (binding: PlaceBinding) => binding.credential === 'shared'

function explain(binding: PlaceBinding, state: ConnectionState, place: ChannelPlace): string {
  const scope = binding.required_scope ?? 'its permission'
  switch (state) {
    case 'missing_permission':
      return `${place.label} does not hold ${scope}${(place.denied_scopes ?? []).includes(scope) ? ' (it is explicitly denied)' : ''}. Add it through a role or a direct grant first.`
    case 'not_configured':
      return "Bound, but the project's shared credential for it is not set up, so the agent cannot use it."
    case 'unknown':
      return 'Bound. Whether its credential is set up cannot be told without asking its provider, which ragbits does not do for a listing.'
    case 'unavailable':
      return `Bound, but its credential could not be resolved or refreshed on the last turn that tried (${when(binding.last_credential?.at)}). The binding is intact.`
    case 'connected':
      return SHARED(binding)
        ? `Bound to ${binding.choices?.find((option) => option.id === binding.choice)?.label ?? "the project's shared credential"}, which other places may use too. Whether the provider answers is not checked.`
        : `Authorized for ${place.label} only. Whether the provider answers is not checked.`
    case 'pending':
      return `Waiting for an operator to finish consent with the provider (until ${when(binding.pending_until)}). Nothing is usable until it completes.`
    case 'revoked':
      return `${binding.last_event?.event === 'unbound' ? 'Unbound' : 'Revoked'} ${when(binding.last_event?.at)}${binding.last_event?.by ? ` by ${binding.last_event.by}` : ''}. Pending consent and refresh work were cancelled, so nothing can restore it silently.`
    default:
      return `The permission is in place, but no credential is ${SHARED(binding) ? 'bound to' : 'authorized for'} this place, so the agent cannot use it.`
  }
}

function ConnectionsTab({
  place,
  rights,
  act,
  confirm,
  toAccess,
}: {
  place: ChannelPlace
  rights: PlaceRights
  act: Act
  confirm: (confirmation: Confirmation) => void
  toAccess: () => void
}) {
  const [checking, setChecking] = useState('')
  // The consent page's link stays on screen: a popup opened after the request returns may be blocked.
  const [consent, setConsent] = useState<{ connection: string; url: string } | null>(null)
  const bindings = place.bindings ?? []
  const bindAccount = async (binding: PlaceBinding) => {
    const result = await act({ name: 'bind_connection', place: place.id, arguments: { connection: binding.connection } })
    const url = result?.authorize_url
    if (typeof url !== 'string') return
    setConsent({ connection: binding.connection, url })
    window.open(url, '_blank', 'noopener')
  }
  const bindShared = (binding: PlaceBinding) => {
    const choices = binding.choices ?? []
    confirm({
      title: `${binding.bound ? 'Switch' : 'Bind'} ${binding.name} ${binding.bound ? 'for' : 'to'} ${place.label}`,
      intro: choices.length
        ? 'Choose a shared credential. Binding gives this place, and only this place, use of it here. Only shared credentials are listed; personal connections, including people\'s Slack connections, can never be bound to a place.'
        : `Binds the project's shared ${binding.name} credential to this place, and only this place. Personal connections, including people's Slack connections, can never be bound to a place.`,
      points: [
        `Everyone in ${place.label} can use it through the agent, linked or not.`,
        binding.bound ? 'What was observed of the credential bound before is not carried over.' : 'Other places are unaffected until they get their own binding.',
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
            place: place.id,
            arguments: credential ? { connection: binding.connection, credential } : { connection: binding.connection },
          }),
        ),
    })
  }
  const unbind = (binding: PlaceBinding) =>
    confirm(
      SHARED(binding)
        ? {
            title: `Unbind ${binding.name} from ${place.label}?`,
            intro: 'The shared credential itself is not deleted.',
            points: [`${place.label} loses ${binding.name} from its next turn.`, 'Other places bound to this credential keep working.', 'Refresh work for this binding is fenced off.'],
            ok: 'Unbind',
            danger: true,
            run: () => acted(act({ name: 'unbind_connection', place: place.id, arguments: { connection: binding.connection } })),
          }
        : {
            title: `Revoke ${binding.name} for ${place.label}?`,
            intro: 'This removes the authorization made specifically for this place.',
            points: [
              `${place.label} loses ${binding.name} from its next turn.`,
              'Pending consent and token refreshes are invalidated, so an old operation cannot restore access.',
              'To use it again, an operator authorizes it again.',
            ],
            ok: 'Revoke',
            danger: true,
            run: () => acted(act({ name: 'unbind_connection', place: place.id, arguments: { connection: binding.connection } })),
          },
    )
  const cancel = (binding: PlaceBinding) =>
    confirm({
      title: `Cancel the authorization of ${binding.name}?`,
      intro: 'The consent link already opened stops working.',
      points: ['Its callback, if it arrives later, keeps nothing.', 'Authorize again whenever you are ready.'],
      ok: 'Cancel authorization',
      danger: true,
      run: () => acted(act({ name: 'cancel_consent', place: place.id, arguments: { connection: binding.connection } })),
    })
  return (
    <div className="placeConnections">
      <p className="placeNote">
        Each connection needs two things: the permission (from Access) and a credential bound to this place. Personal
        connections never show up here, and a person's Slack connection can never become a place's.
      </p>
      {bindings.length === 0 && <div className="empty">This project declares no connection a place can hold.</div>}
      {bindings.map((binding) => {
        const state = connectionState(binding)
        const enabled = place.status === 'enabled'
        const button = (label: string, run: () => void, primary = false) => (
          <button type="button" className={primary ? 'btn primary' : 'btn'} disabled={!rights.manage || !enabled} onClick={run}>
            {label}
          </button>
        )
        return (
          <div className="placeConnection" key={binding.connection} data-testid={`connection-${binding.connection}`}>
            <div>
              <b>{binding.name}</b> <span className={`pill placeState ${state}`}>{STATE_LABELS[state]}</span>
              <small>
                {SHARED(binding) ? 'Shared credential, explicit binding' : 'Per-place authorization'}
                {binding.required_scope && <> · needs {binding.required_scope}</>}
              </small>
              <small>{explain(binding, state, place)}</small>
            </div>
            <div className="placeActions">
              {state === 'missing_permission' && (
                <button type="button" className="btn" onClick={toAccess}>
                  Go to Access
                </button>
              )}
              {(state === 'unbound' || state === 'revoked') &&
                (SHARED(binding)
                  ? button(state === 'revoked' ? 'Bind again' : 'Bind credential', () => bindShared(binding), true)
                  : button(state === 'revoked' ? 'Authorize again' : `Authorize for ${place.label}`, () => void bindAccount(binding), true))}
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
              {!rights.manage && <small className="placeNeeds">{NEEDS.manage}</small>}
              {rights.manage && !enabled && <small className="placeNeeds">Enable the place first</small>}
            </div>
            {consent?.connection === binding.connection && (
              <p className="placeNote placeConsent">
                Finish the consent with the account this place should use:{' '}
                <a href={consent.url} target="_blank" rel="noreferrer noopener">
                  open the provider's consent page
                </a>
                . It expires in a few minutes; cancel it here if it should not complete.
              </p>
            )}
            {checking === binding.connection && <AccessCheck place={place} binding={binding} state={state} />}
          </div>
        )
      })}
    </div>
  )
}

type Mark = 'ok' | 'bad' | 'skip' | 'wait'

function AccessCheck({ place, binding, state }: { place: ChannelPlace; binding: PlaceBinding; state: ConnectionState }) {
  const enabled = place.status === 'enabled'
  const scope = binding.required_scope
  const row = scope ? (place.provenance ?? []).find((entry) => entry.scope === scope) : undefined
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
    { title: 'Place is enabled', detail: enabled ? `${place.label} accepts mentions.` : `${place.label} is ${place.status}. Nothing runs here.`, mark: enabled ? 'ok' : 'bad' },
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
    { title: 'Credential for this place', detail: credential[1], mark: credential[0] },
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
    unbound: ['Not usable: no credential.', 'An operator with Manage channel places.'],
    pending: ['Not usable yet: consent is not finished.', 'The operator who started the authorization, or anyone with Manage channel places to cancel it.'],
    connected: [enabled ? 'Usable here, as far as ragbits can tell.' : 'Usable once the place is enabled.', 'An operator with Manage channel places can unbind or revoke.'],
    unknown: ['Unknown: bound, but whether its credential is set up is not known here.', 'Whoever configures the project\'s connections can tell; the last turn that used it is shown above.'],
    unavailable: ['Not usable right now: the credential did not resolve.', 'An operator with Manage channel places can authorize it again; check the provider too.'],
    not_configured: ['Not usable: the shared credential is not set up.', "Whoever configures the project's connections."],
    revoked: ['Not usable: revoked.', 'An operator with Manage channel places can bind it again.'],
  }
  const [verdict, who] = verdicts[state]
  const marks: Record<Mark, string> = { ok: 'OK', bad: '!', skip: '–', wait: '…' }
  return (
    <section className="placeCheck" aria-label={`Access check for ${binding.name}`}>
      <h3>
        Can the agent use {binding.name} in {place.label}?
      </h3>
      <ol>
        {checks.map((check) => (
          <li key={check.title} className={`placeCheckStep ${check.mark}`}>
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

function ConversationsTab({ project, channelId, place, rights }: { project: string; channelId: string; place: ChannelPlace; rights: PlaceRights }) {
  const [page, setPage] = useState<PlaceConversationPage | null>(null)
  const [offset, setOffset] = useState(0)
  const [error, setError] = useState('')
  useEffect(() => {
    if (!rights.conversations) return
    let live = true
    setError('')
    placeConversations(project, channelId, place.id, { offset, limit: PAGE })
      .then((answer) => live && setPage(answer))
      .catch((cause) => live && setError(cause instanceof Error ? cause.message : String(cause)))
    return () => {
      live = false
    }
  }, [project, channelId, place.id, offset, rights.conversations])
  if (!rights.conversations) return <p className="placeNeeds">{NEEDS.conversations} to list this place's conversations.</p>
  return (
    <div>
      <p className="placeNote">
        Threads in {place.label} belong to the place, not to whoever started them, and do not appear in participants' personal
        web history. Open one to read it, read-only.
      </p>
      {error && <p role="alert" className="error">{error}</p>}
      {page === null && !error && <div className="empty">Loading…</div>}
      {page !== null && page.conversations.length === 0 && <div className="empty">No conversation in this place yet.</div>}
      {page !== null && page.conversations.length > 0 && (
        <table className="placeTable">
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
        <div className="placeForms">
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
  place,
  rights,
  confirm,
}: {
  project: string
  channelId: string
  place: ChannelPlace
  rights: PlaceRights
  confirm: (confirmation: Confirmation) => void
}) {
  const [page, setPage] = useState<PlaceMemoryPage | null>(null)
  const [offset, setOffset] = useState(0)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const load = useCallback(async () => {
    setError('')
    try {
      setPage(await placeMemory(project, channelId, place.id, { offset, limit: PAGE, search: query }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [project, channelId, place.id, offset, query])
  useEffect(() => {
    if (rights.memoryRead) void load()
  }, [load, rights.memoryRead])
  if (!rights.memoryRead) return <p className="placeNeeds">{NEEDS.memoryRead} to browse what this place remembers.</p>
  const forget = (id: string, content: string) =>
    confirm({
      title: 'Forget this memory?',
      intro: `“${content}”`,
      points: [`The agent no longer recalls it in ${place.label}.`, 'This cannot be undone; nothing anyone said in a thread is changed.'],
      ok: 'Forget',
      danger: true,
      // A refusal throws: the dialog keeps it, and stays to retry. Only a forget that happened reloads.
      run: async () => {
        await forgetPlaceMemory(project, channelId, place.id, id)
        setNotice('Forgotten.')
        await load()
        return true
      },
    })
  return (
    <div>
      <p className="placeNote">
        What {place.label} remembers, from its own conversations. Personal memory is never shown or imported here.
      </p>
      <form
        className="placeForms"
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
      {notice && <p className="placeNote">{notice}</p>}
      {page === null && !error && <div className="empty">Loading…</div>}
      {page !== null && !page.available && <div className="empty">{page.reason}</div>}
      {page !== null && page.available && page.entries.length === 0 && (
        <div className="empty">{query ? 'No memory matches.' : 'This place remembers nothing yet.'}</div>
      )}
      {page !== null && page.available && page.entries.length > 0 && (
        <ul className="placeMemory">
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
                <small className="placeNeeds">{NEEDS.memoryManage}</small>
              )}
            </li>
          ))}
        </ul>
      )}
      {page !== null && page.available && page.total > PAGE && (
        <div className="placeForms">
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
