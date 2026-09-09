import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { parseSettingsConfig } from '../src/schema'
import { SettingsModal } from '../src/SettingsModal'

it('edits string lists without losing embedded whitespace or empty entries', async () => {
    const form = parseSettingsConfig({ form: { properties: {
        selected: { type: 'array', items: { type: 'string' }, title: 'Selection' },
        unsupported: { type: 'array', items: { type: 'object' } },
    } } })!
    expect(form.fields.map(field => field.name)).toEqual(['selected'])
    const save = vi.fn().mockResolvedValue(undefined)
    render(<SettingsModal form={form} saved={{ selected: ['a\nb', 'old'] }} onSave={save} onClose={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove Selection 2' }))
    fireEvent.click(screen.getByRole('button', { name: 'Add Selection' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(save).toHaveBeenCalledWith({ selected: ['a\nb', ''] }))
})
