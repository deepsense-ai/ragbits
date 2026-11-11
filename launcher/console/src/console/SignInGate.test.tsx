import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { SignInGate } from './SignInGate'

const SIGNED_OUT = { authenticated: false, password_login: true, providers: [{ name: 'google', display_name: 'Google', configured: true, kind: 'oidc' }], edge_configured: false }
const SIGNED_IN = { ...SIGNED_OUT, authenticated: true, subject: 'ada@example.com' }

let authenticated: boolean
let replace: ReturnType<typeof vi.fn>

function open(search: string) {
  replace = vi.fn()
  vi.stubGlobal('location', { ...window.location, search, href: `http://localhost/admin/${search}`, pathname: '/admin/', replace })
}

beforeEach(() => {
  authenticated = false
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/api/session') return new Response(JSON.stringify(authenticated ? SIGNED_IN : SIGNED_OUT))
    if (url === '/api/me') return new Response(null, { status: 401 })
    if (url === '/api/login' && init?.method === 'POST') {
      authenticated = true
      return new Response('{}')
    }
    return new Response(null, { status: 404 })
  }))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const console_ = () => <SignInGate>{() => <p>console</p>}</SignInGate>

it('makes every way in an application sign-in that finishes at return_to', async () => {
  open('?return_to=%2Foauth%2Fauthorize%3Frequest%3Dabc')
  render(console_())
  const google = await screen.findByRole('link', { name: 'Continue with Google' })
  expect(google.getAttribute('href')).toBe('/api/auth/login/google?application=true&return_to=%2Foauth%2Fauthorize%3Frequest%3Dabc')

  fireEvent.change(screen.getByPlaceholderText('you@company.com'), { target: { value: 'ada@example.com' } })
  fireEvent.change(document.querySelector('input[type=password]')!, { target: { value: 'a long enough password' } })
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
  await waitFor(() => expect(replace).toHaveBeenCalledWith('/oauth/authorize?request=abc'))
  expect(screen.queryByText('console')).toBeNull()
})

it('ignores an unsafe return_to and signs in to the console', async () => {
  open('?return_to=https%3A%2F%2Fevil.example%2F')
  render(console_())
  const google = await screen.findByRole('link', { name: 'Continue with Google' })
  expect(google.getAttribute('href')).toBe('/api/auth/login/google')
  fireEvent.change(screen.getByPlaceholderText('you@company.com'), { target: { value: 'ada@example.com' } })
  fireEvent.change(document.querySelector('input[type=password]')!, { target: { value: 'a long enough password' } })
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
  expect(await screen.findByText('console')).toBeTruthy()
  expect(replace).not.toHaveBeenCalled()
})

it('offers the way back, without hopping, to a browser already signed in', async () => {
  authenticated = true
  open('?return_to=%2Foauth%2Fauthorize')
  render(console_())
  expect((await screen.findByRole('link', { name: 'Continue' })).getAttribute('href')).toBe('/oauth/authorize')
  expect(replace).not.toHaveBeenCalled()
})
