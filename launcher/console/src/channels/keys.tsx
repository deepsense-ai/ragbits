/**
 * A channel's service account keys (the MCP channel): the keys a caller authenticates with, each
 * acting as one service account — a ragbits account that is not a person.
 *
 * The list shows a key's prefix only. Minting answers the secret once; it is shown here until the
 * panel closes or another key is minted, and nowhere after that. Minting names a service account —
 * an existing one, or a new name the project creates — so it needs Manage project users beside
 * Manage channel locations, which the launcher enforces either way; revoking needs the latter.
 */
import { type FormEvent, useState } from 'react'

import type { ChannelActionRequest, ChannelKey, ConsoleChannel, MintedKey } from './api'
import { CopyButton } from './CopyButton'
import type { LocationRights } from './locations'

/** The channel actions this panel owns; any other action belongs to the channel's locations. */
export const KEY_ACTIONS: ReadonlySet<string> = new Set(['mint_key', 'revoke_key'])

type Act = (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>

const NEEDS_MANAGE = 'Needs Manage channel locations'
const NEEDS_USERS = 'Needs Manage project users — a key acts as a service account, which this names or creates'

function when(iso: string | null): string {
  if (!iso) return '—'
  const at = new Date(iso)
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleString()
}

function minted(result: Record<string, unknown> | null): MintedKey | null {
  if (!result || typeof result.secret !== 'string' || !result.secret) return null
  const key = result.key as ChannelKey | undefined
  return key && typeof key === 'object' ? { key, secret: result.secret } : null
}

export function KeysPanel({ channel, rights, act }: { channel: ConsoleChannel; rights: LocationRights; act: Act }) {
  const keys = channel.keys ?? []
  const accounts = channel.options?.service_accounts ?? []
  const [account, setAccount] = useState('')
  const [label, setLabel] = useState('')
  const [busy, setBusy] = useState(false)
  // The secret lives only in this state: gone when the panel unmounts or the next key is minted.
  const [secret, setSecret] = useState<MintedKey | null>(null)
  const [confirming, setConfirming] = useState('')
  const canMint = rights.manage && rights.roles
  const mintNeeds = !rights.manage ? NEEDS_MANAGE : !rights.roles ? NEEDS_USERS : ''

  const mint = async (event: FormEvent) => {
    event.preventDefault()
    if (!canMint || busy || !account.trim()) return
    setBusy(true)
    setSecret(null)
    try {
      const result = minted(
        await act({ name: 'mint_key', arguments: { service_account: account.trim(), label: label.trim() } }),
      )
      if (result) {
        setSecret(result)
        setLabel('')
      }
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (key: ChannelKey) => {
    setBusy(true)
    try {
      await act({ name: 'revoke_key', arguments: { key: key.id } })
      setConfirming('')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="panel" aria-label="Service account keys">
      <div className="panelHead">
        <div>
          <h2>Service account keys</h2>
          <p>
            Keys a client signs in to this channel with. Each acts as a service account — a ragbits account that is not a
            person — and reaches what that account may reach. Only a key's prefix is kept on view; its secret is shown once,
            when it is minted.
          </p>
        </div>
      </div>
      {secret && (
        <div className="keySecret" role="status" aria-label="New key secret">
          <p>
            <b>Copy it now — it won't be shown again.</b> The key <b>{secret.key.label || secret.key.prefix}</b> acts as{' '}
            <code className="mono">{secret.key.service_account}</code>.
          </p>
          <div className="keySecretValue">
            <code className="mono">{secret.secret}</code>
            <CopyButton text={secret.secret} label="Copy the key secret" />
          </div>
        </div>
      )}
      {keys.length === 0 ? (
        <div className="empty">No key is minted for this channel.</div>
      ) : (
        <table className="locationTable">
          <thead>
            <tr>
              <th>Key</th>
              <th>Service account</th>
              <th>Created</th>
              <th>Last used</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {keys.map((key) => (
              <tr key={key.id} data-testid={`key-${key.id}`}>
                <td>
                  <b>{key.label || key.prefix}</b>
                  <small className="mono">{key.prefix}…</small>
                  {key.resource && <small className="mono">{key.resource}</small>}
                </td>
                <td className="mono">{key.service_account}</td>
                <td>
                  {when(key.created_at)}
                  {key.created_by && <small>by {key.created_by}</small>}
                </td>
                <td>{key.last_used_at ? when(key.last_used_at) : 'Never'}</td>
                <td>
                  {confirming === key.id ? (
                    <span className="locationActions">
                      <button type="button" className="btn danger" disabled={busy} onClick={() => void revoke(key)}>
                        Confirm revoke
                      </button>
                      <button type="button" className="btn" disabled={busy} onClick={() => setConfirming('')}>
                        Cancel
                      </button>
                    </span>
                  ) : (
                    <button
                      type="button"
                      className="btn"
                      disabled={!rights.manage || busy}
                      title={rights.manage ? 'A client using it is refused from its next call' : NEEDS_MANAGE}
                      onClick={() => setConfirming(key.id)}
                    >
                      Revoke
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {!rights.manage && keys.length > 0 && <p className="locationNeeds">{NEEDS_MANAGE} to revoke a key.</p>}
      <form className="locationForms keyMint" onSubmit={(event) => void mint(event)} aria-label="Mint a key">
        <label>
          Service account
          <input
            list={`${channel.id}-service-accounts`}
            value={account}
            onChange={(event) => setAccount(event.target.value)}
            placeholder="existing or new name"
            disabled={!canMint}
          />
          <datalist id={`${channel.id}-service-accounts`}>
            {accounts.map((name) => (
              <option key={name} value={name} />
            ))}
          </datalist>
        </label>
        <label>
          Label
          <input value={label} onChange={(event) => setLabel(event.target.value)} placeholder="e.g. Claude Desktop" disabled={!canMint} />
        </label>
        <button type="submit" className="btn primary" disabled={!canMint || busy || !account.trim()}>
          Mint key
        </button>
        {mintNeeds && <span className="locationNeeds">{mintNeeds}</span>}
      </form>
    </section>
  )
}
