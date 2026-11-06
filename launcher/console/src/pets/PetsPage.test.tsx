import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { PetsPage } from './PetsPage'
import { PETS_READ, PETS_MANAGE } from '../permissions'

const pets = [
  { id: 'rabbit', name: 'Rabbit', description: '', completed_turns: 0, unlocked: true, access: 'automatic' },
  { id: 'whale', name: 'Whale', description: '', completed_turns: 10, unlocked: false, access: 'automatic' },
]
const collection = { selected: 'rabbit', enabled: true, completed_turns: 2, pets }
const permissions = { allow: [{ permission: PETS_READ, projects: ['demo'] }, { permission: PETS_MANAGE, projects: ['demo'] }], deny: [] }
afterEach(() => { cleanup(); vi.unstubAllGlobals(); })

it('previews every pet and changes animations without granting access', async () => {
  const request = vi.fn(async () => new Response(JSON.stringify({ pets })))
  vi.stubGlobal('fetch', request)
  const { container } = render(<PetsPage project="demo" permissions={permissions} />)
  await screen.findByRole('heading', { name: 'Whale' })
  fireEvent.change(screen.getByLabelText('Animation'), { target: { value: 'bug-hunt' } })
  expect(container.querySelectorAll('.ragbits-pet-scene-hunt')).toHaveLength(2)
  expect(request).toHaveBeenCalledTimes(1)
  expect(screen.getAllByRole('option')).toHaveLength(14)
})

it('loads a specific person and sends only the intended access change', async () => {
  const request = vi.fn(async (_url: string, init?: RequestInit) => new Response(JSON.stringify(init || _url.includes('/users/') ? collection : { pets })))
  vi.stubGlobal('fetch', request)
  render(<PetsPage project="demo" permissions={permissions} />)
  await screen.findByRole('heading', { name: 'Whale' })
  fireEvent.change(screen.getByLabelText('Account ID or email'), { target: { value: 'alice@example.com' } })
  fireEvent.click(screen.getByRole('button', { name: 'View collection' }))
  fireEvent.change(await screen.findByLabelText('Access'), { target: { value: 'grant' } })
  await waitFor(() => expect(request).toHaveBeenCalledTimes(3))
  expect(JSON.parse(request.mock.calls[2][1]!.body as string)).toEqual({ user_id: 'alice@example.com', pet_id: 'whale', access: 'grant' })
})

it('does not load a collection for a project outside the reader grant', () => {
  const request = vi.fn()
  vi.stubGlobal('fetch', request)
  render(<PetsPage project="other" permissions={permissions} />)
  expect(screen.getByRole('alert')).toBeInTheDocument()
  expect(request).not.toHaveBeenCalled()
})
