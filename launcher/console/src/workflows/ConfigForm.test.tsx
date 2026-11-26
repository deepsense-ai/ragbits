import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import type { RJSFSchema } from '@rjsf/utils'
import { ConfigForm, fixedBindings, groupSchema } from './ConfigForm'

afterEach(cleanup)

/** Lead Triage, trimmed to one field of every shape the renderer must handle. */
const schema: RJSFSchema = {
  type: 'object',
  title: 'LeadTriageConfig',
  description: 'Trigger binding, rubric tables, routing and budgets.',
  sections: [
    { id: 'trigger', title: 'Trigger', description: 'Where the bot listens' },
    { id: 'routing', title: 'Routing', description: 'Who owns the lead' },
    { id: 'output', title: 'Thread output', description: 'What the bot posts back' },
    { id: 'budgets', title: 'Budgets & API', description: 'Caps on research' },
  ],
  properties: {
    channel_id: { type: 'string', title: 'Channel Id', description: 'Channel carrying leads.', section: 'trigger', order: 1, mono: true },
    wanted_list: { type: 'array', items: { type: 'string' }, title: 'Wanted List', description: 'Target-account domains.', section: 'trigger', order: 2, entity: 'domain' },
    owner_us: { type: 'string', title: 'Owner Us', description: 'Slack id owning every US lead.', section: 'routing', order: 1, mono: true },
    owner_us_label: { type: 'string', title: 'Owner Us Label', section: 'routing', pair: 'owner_us' },
    scheduler_link_us: { type: 'string', title: 'Scheduler Link Us', description: 'Recorded in the analysis file.', section: 'routing', order: 2 },
    scheduler_link_eu: { type: 'string', title: 'Scheduler Link Eu', section: 'routing', pair: 'scheduler_link_us', labelled: true },
    post_failure_note: { type: 'boolean', title: 'Post Failure Note', description: 'Post a terse note when a run fails.', section: 'output', order: 1 },
    partner_score_floor: { anyOf: [{ type: 'integer' }, { type: 'null' }], title: 'Partner Score Floor', description: 'None applies no floor.', section: 'budgets', order: 2 },
    hubspot_api_base: { type: 'string', title: 'Hubspot Api Base', description: 'HubSpot REST API base URL.', section: 'budgets', order: 1, span: 2, mono: true },
    project_area_buckets: { type: 'object', additionalProperties: { type: 'string' }, title: 'Project Area Buckets', description: 'Bucket per area.', section: 'budgets', order: 3, entity: 'bucket' },
    orphan: { type: 'string', title: 'Orphan' },
    prop_source: { type: 'string', title: 'Prop Source', default: 'sheet', admin_editable: false },
  },
} as RJSFSchema

function Harness({ initial = {} }: { initial?: Record<string, unknown> }) {
  const [data, setData] = useState<Record<string, unknown>>(initial)
  return (
    <>
      <ConfigForm id="cfg" schema={schema} formData={data} onChange={setData} onSubmit={() => {}} />
      <output data-testid="data">{JSON.stringify(data)}</output>
    </>
  )
}
const data = () => JSON.parse(screen.getByTestId('data').textContent ?? '{}')

it('groups editable fields into the declared sections in order and parks the rest in an unlabelled one', () => {
  const sections = groupSchema(schema)
  expect(sections.map((s) => s.title)).toEqual(['Trigger', 'Routing', 'Thread output', 'Budgets & API', null])
  expect(sections[0].fields.map((f) => f.key)).toEqual(['channel_id', 'wanted_list'])
  expect(sections[3].fields.map((f) => f.key)).toEqual(['hubspot_api_base', 'partner_score_floor', 'project_area_buckets'])
  expect(sections[4].fields.map((f) => f.key)).toEqual(['orphan'])
  expect(sections.flatMap((s) => s.fields.map((f) => f.key))).not.toContain('prop_source')
})

it('renders one unlabelled card when the schema declares no sections', () => {
  const flat: RJSFSchema = { type: 'object', properties: { a: { type: 'string', title: 'A' }, b: { type: 'string', title: 'B' } } }
  expect(groupSchema(flat)).toEqual([{ id: null, title: null, description: null, fields: [expect.objectContaining({ key: 'a' }), expect.objectContaining({ key: 'b' })] }])
  render(<ConfigForm id="cfg" schema={flat} formData={{}} onChange={() => {}} onSubmit={() => {}} />)
  expect(screen.queryByRole('heading', { level: 3 })).toBeNull()
  expect(screen.getByLabelText('A')).toBeInTheDocument()
})

it('lists sections as headings so the form is navigable by heading', () => {
  render(<Harness />)
  expect(screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual(['Trigger', 'Routing', 'Thread output', 'Budgets & API'])
})

it('merges a pair into one field with two inputs, keeping a labelled pair’s second label', () => {
  render(<Harness initial={{ owner_us: 'U1', owner_us_label: 'Ada', scheduler_link_us: '', scheduler_link_eu: '' }} />)
  const owner = screen.getByLabelText('Owner Us')
  expect(owner).toHaveValue('U1')
  const cell = owner.closest('[data-field]')!
  expect(within(cell as HTMLElement).getAllByRole('textbox')).toHaveLength(2)
  expect(within(cell as HTMLElement).getByLabelText('Owner Us Label')).toHaveValue('Ada')
  expect(within(cell as HTMLElement).queryByText('Owner Us Label')).toBeNull()
  const scheduler = screen.getByLabelText('Scheduler Link Us').closest('[data-field]')!
  expect(within(scheduler as HTMLElement).getByText('Scheduler Link Eu')).toBeInTheDocument()
  fireEvent.change(within(cell as HTMLElement).getByLabelText('Owner Us Label'), { target: { value: 'Grace' } })
  expect(data().owner_us_label).toBe('Grace')
})

it('offers a labelled empty state with an Add action for an empty list and an empty mapping', () => {
  render(<Harness />)
  const list = screen.getByText('Wanted List').closest('[data-field]') as HTMLElement
  expect(within(list).getByText('No domains added')).toBeInTheDocument()
  fireEvent.click(within(list).getByRole('button', { name: 'Add domain' }))
  expect(data().wanted_list).toHaveLength(1)
  const map = screen.getByText('Project Area Buckets').closest('[data-field]') as HTMLElement
  expect(within(map).getByText('No buckets defined')).toBeInTheDocument()
  fireEvent.click(within(map).getByRole('button', { name: 'Add bucket' }))
  expect(Object.keys(data().project_area_buckets)).toHaveLength(1)
})

it('lists entries of a list and a mapping as rows with a remove and an add action', () => {
  render(<Harness initial={{ wanted_list: ['acme.com'], project_area_buckets: { rag: 'keep_up' } }} />)
  const list = screen.getByText('Wanted List').closest('[data-field]') as HTMLElement
  expect(within(list).getByRole('textbox')).toHaveValue('acme.com')
  expect(within(list).queryByText(/Wanted List-1/)).toBeNull()
  fireEvent.click(within(list).getByRole('button', { name: 'Add domain' }))
  expect(data().wanted_list).toHaveLength(2)
  fireEvent.click(within(list).getAllByRole('button', { name: 'Remove' })[0])
  expect(data().wanted_list).toHaveLength(1)
  const map = screen.getByText('Project Area Buckets').closest('[data-field]') as HTMLElement
  expect(within(map).getByDisplayValue('rag')).toBeInTheDocument()
  expect(within(map).getByDisplayValue('keep_up')).toBeInTheDocument()
  fireEvent.click(within(map).getByRole('button', { name: 'Remove' }))
  expect(data().project_area_buckets).toEqual({})
})

it('treats a blank nullable number as null and a typed one as a number', () => {
  render(<Harness initial={{ partner_score_floor: 40 }} />)
  const floor = screen.getByLabelText('Partner Score Floor')
  expect(floor).toHaveValue(40)
  fireEvent.change(floor, { target: { value: '' } })
  expect(data().partner_score_floor).toBeNull()
  fireEvent.change(floor, { target: { value: '55' } })
  expect(data().partner_score_floor).toBe(55)
})

it('renders a nullable list as the list itself, with the empty state when unset', () => {
  const optional: RJSFSchema = {
    type: 'object',
    properties: {
      command_channels: { anyOf: [{ type: 'array', items: { type: 'string' } }, { type: 'null' }], default: null, title: 'Command Channels', entity: 'channel' },
      note: { anyOf: [{ type: 'string' }, { type: 'null' }], default: null, title: 'Note' },
    },
  } as RJSFSchema
  function Optional() {
    const [data, setData] = useState<Record<string, unknown>>({ command_channels: null, note: null })
    return (
      <>
        <ConfigForm id="cfg" schema={optional} formData={data} onChange={setData} onSubmit={() => {}} />
        <output data-testid="data">{JSON.stringify(data)}</output>
      </>
    )
  }
  render(<Optional />)
  expect(screen.queryByRole('combobox')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }))
  expect(data().command_channels).toHaveLength(1)
  fireEvent.change(screen.getByLabelText('Note'), { target: { value: 'hi' } })
  expect(data().note).toBe('hi')
})

// MentionCommandConfig.command_channels and SlackEchoConfig.channel in a real application use these shapes.
const nullableConfig: RJSFSchema = {
  type: 'object',
  properties: {
    command_channels: { anyOf: [{ type: 'array', items: { type: 'string' } }, { type: 'null' }], default: null, title: 'Command Channels', entity: 'channel' },
    channel: { anyOf: [{ type: 'string' }, { type: 'null' }], default: null, title: 'Channel' },
    note: { type: 'string', title: 'Note' },
  },
}

function NullableConfig({ initial, saved }: { initial: Record<string, unknown>; saved: (data: Record<string, unknown>) => void }) {
  const [draft, setDraft] = useState(initial)
  return (
    <>
      <ConfigForm id="nullableConfig" schema={nullableConfig} formData={draft} onChange={setDraft} onSubmit={() => saved(draft)} />
      <button type="submit" form="nullableConfig">Save</button>
    </>
  )
}

it.each([
  { command_channels: null, channel: null },
  { command_channels: [], channel: '' },
])('saves an unrelated edit without changing nullable values: %j', (initial) => {
  const saved = vi.fn()
  render(<NullableConfig initial={{ ...initial, note: 'old' }} saved={saved} />)
  expect(screen.queryByRole('combobox')).toBeNull()
  fireEvent.change(screen.getByLabelText('Note'), { target: { value: 'new' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(saved).toHaveBeenCalledExactlyOnceWith({ ...initial, note: 'new' })
})

it('saves explicitly cleared nullable controls as empty overrides', () => {
  const saved = vi.fn()
  render(<NullableConfig initial={{ command_channels: null, channel: null, note: 'old' }} saved={saved} />)
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }))
  fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
  fireEvent.change(screen.getByLabelText('Channel'), { target: { value: 'C123' } })
  fireEvent.change(screen.getByLabelText('Channel'), { target: { value: '' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(saved).toHaveBeenCalledExactlyOnceWith({ command_channels: [], channel: '', note: 'old' })
})

it('validates nullable values against the original schema, including required and value constraints', () => {
  const saved = vi.fn()
  const constrained: RJSFSchema = {
    type: 'object',
    required: ['channel'],
    properties: {
      channel: { anyOf: [{ type: 'string', minLength: 3 }, { type: 'null' }], title: 'Channel' },
    },
  }
  function Constrained() {
    const [draft, setDraft] = useState<Record<string, unknown>>({ channel: null })
    return (
      <>
        <ConfigForm id="constrained" schema={constrained} formData={draft} onChange={setDraft} onSubmit={() => saved(draft)} />
        <button type="submit" form="constrained">Save</button>
      </>
    )
  }
  render(<Constrained />)
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(saved).toHaveBeenCalledExactlyOnceWith({ channel: null })
  fireEvent.change(screen.getByLabelText('Channel'), { target: { value: 'C' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(saved).toHaveBeenCalledOnce()
  expect(screen.getAllByText(/must NOT have fewer than 3 characters/).length).toBeGreaterThan(0)
})

it('renders a boolean as a whole-row checkbox with its description under the title', () => {
  render(<Harness initial={{ post_failure_note: false }} />)
  const box = screen.getByRole('checkbox', { name: 'Post Failure Note' })
  expect(box).not.toBeChecked()
  fireEvent.click(screen.getByText('Post a terse note when a run fails.'))
  expect(data().post_failure_note).toBe(true)
})

it('describes every input by its schema description and marks mono and wide fields', () => {
  render(<Harness />)
  const channel = screen.getByLabelText('Channel Id')
  expect(channel).toHaveAccessibleDescription('Channel carrying leads.')
  expect(channel).toHaveAttribute('data-mono', 'true')
  expect(screen.getByLabelText('Hubspot Api Base').closest('[data-field]')).toHaveAttribute('data-span', '2')
})

it('collects fixed bindings with their current or default value, and excludes them from the form', () => {
  expect(fixedBindings(schema, { prop_source: 'crm' })).toEqual([{ key: 'prop_source', title: 'Prop Source', value: 'crm' }])
  expect(fixedBindings(schema, {})).toEqual([{ key: 'prop_source', title: 'Prop Source', value: 'sheet' }])
  render(<Harness />)
  expect(screen.queryByLabelText('Prop Source')).toBeNull()
})
