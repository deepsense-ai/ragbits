/**
 * The workflow configuration form: a JSON schema rendered as labelled sections of fields.
 *
 * The schema is the application's pydantic model, so its titles and descriptions are printed
 * verbatim. Layout comes from optional metadata the model may carry (`sections` at the root;
 * `section`, `order`, `pair`, `labelled`, `span`, `mono`, `entity` on a property) — grouping is
 * data, not per-workflow markup, so a workflow added later inherits the layout. A schema without
 * `sections` renders as one unlabelled card. Properties marked `admin_editable: false` are set in
 * code: they stay out of the form and are listed read-only by `fixedBindings`.
 *
 * RJSF still owns the state, validation and the populated shapes of lists and mappings; this file
 * supplies the templates and widgets that give every field the console's cell.
 */
import { useMemo, type ReactNode } from 'react'
import Form, { getDefaultRegistry } from '@rjsf/core'
import validator from '@rjsf/validator-ajv8'
import {
  ADDITIONAL_PROPERTY_FLAG,
  enumOptionsIndexForValue,
  enumOptionsValueForIndex,
  type ArrayFieldTemplateProps,
  type FieldProps,
  type FieldTemplateProps,
  type ObjectFieldTemplateProps,
  type RJSFSchema,
  type UiSchema,
  type WidgetProps,
  type WrapIfAdditionalTemplateProps,
} from '@rjsf/utils'
import { I } from '../console/Icons'

/** A section the schema declares at its root: `sections: [{ id, title, description }]`. */
interface SectionMeta {
  id: string
  title: string
  description?: string
}

/** The layout metadata one property may carry, over the JSON schema keywords. */
interface PropertyMeta {
  title?: string
  description?: string
  default?: unknown
  admin_editable?: boolean
  section?: string
  order?: number
  /** The key this property is the second half of: it renders inside that field's cell. */
  pair?: string
  /** For a pair: keep this half's own label above its input (`Scheduler Link Eu`). */
  labelled?: boolean
  span?: number
  mono?: boolean
  /** Singular noun for an empty list or mapping: "No domains added", "Add domain". */
  entity?: string
  type?: string | string[]
  format?: string
  anyOf?: RJSFSchema[]
}

export interface FieldSpec {
  key: string
  title: string
  description: string | null
  boolean: boolean
  span: number
  partner: { key: string; title: string; labelled: boolean } | null
}

export interface Section {
  id: string | null
  title: string | null
  description: string | null
  fields: FieldSpec[]
}

const meta = (schema: RJSFSchema, key: string): PropertyMeta =>
  (schema.properties?.[key] ?? {}) as PropertyMeta

const editable = (schema: RJSFSchema): string[] =>
  Object.keys(schema.properties ?? {}).filter((key) => meta(schema, key).admin_editable !== false)

const isBoolean = (property: PropertyMeta) => (optionalBranch(property as RJSFSchema) ?? property).type === 'boolean'

/** Editable properties grouped into the declared sections, in declared then `order` order. */
export function groupSchema(schema: RJSFSchema): Section[] {
  const keys = editable(schema)
  const partners = new Map<string, string>()
  for (const key of keys) {
    const pair = meta(schema, key).pair
    if (pair && keys.includes(pair)) partners.set(pair, key)
  }
  const halves = new Set(partners.values())
  const primaries = keys.filter((key) => !halves.has(key))
  const field = (key: string): FieldSpec => {
    const property = meta(schema, key),
      partnerKey = partners.get(key),
      partner = partnerKey ? meta(schema, partnerKey) : null
    return {
      key,
      title: property.title ?? key,
      description: property.description ?? null,
      boolean: isBoolean(property),
      // A pair is two inputs side by side: it takes the row, whatever the grid would give it.
      span: property.span === 2 || partnerKey ? 2 : 1,
      partner: partnerKey && partner ? { key: partnerKey, title: partner.title ?? partnerKey, labelled: partner.labelled === true } : null,
    }
  }
  const ordered = (members: string[]) =>
    members
      .map((key, index) => ({ key, index, order: meta(schema, key).order ?? Number.MAX_SAFE_INTEGER }))
      .sort((a, b) => a.order - b.order || a.index - b.index)
      .map(({ key }) => field(key))
  const declared = ((schema as { sections?: SectionMeta[] }).sections ?? []).filter(
    (section) => typeof section?.id === 'string',
  )
  const known = new Set(declared.map((section) => section.id))
  const sections: Section[] = declared.map((section) => ({
    id: section.id,
    title: section.title,
    description: section.description ?? null,
    fields: ordered(primaries.filter((key) => meta(schema, key).section === section.id)),
  }))
  const rest = primaries.filter((key) => !known.has(meta(schema, key).section ?? ''))
  if (rest.length) sections.push({ id: null, title: null, description: null, fields: ordered(rest) })
  return sections.filter((section) => section.fields.length)
}

export interface FixedBinding {
  key: string
  title: string
  value: string
}

/** The `admin_editable: false` properties with the value the workflow runs with. */
export function fixedBindings(schema: RJSFSchema, config: Record<string, unknown>): FixedBinding[] {
  return Object.keys(schema.properties ?? {})
    .filter((key) => meta(schema, key).admin_editable === false)
    .map((key) => {
      const value = config[key] ?? meta(schema, key).default ?? null
      return {
        key,
        title: meta(schema, key).title ?? key,
        value: typeof value === 'string' ? value : JSON.stringify(value),
      }
    })
}

const describedBy = (id: string, schema: RJSFSchema) =>
  typeof schema.description === 'string' && schema.description ? `${id}__desc` : undefined

const numeric = (schema: RJSFSchema) => schema.type === 'integer' || schema.type === 'number'

function TextWidget({ id, value, onChange, disabled, readonly, required, label, schema, options, onBlur, onFocus }: WidgetProps) {
  const property = schema as PropertyMeta
  const number = numeric(schema)
  return (
    <input
      id={id}
      type={number ? 'number' : property.format === 'uri' ? 'url' : 'text'}
      value={value ?? ''}
      required={required}
      disabled={disabled || readonly}
      aria-label={label || undefined}
      aria-describedby={describedBy(id, schema)}
      data-mono={property.mono || property.format === 'uri' ? 'true' : undefined}
      data-numeric={number ? 'true' : undefined}
      onChange={(event) => {
        const raw = event.target.value
        if (raw === '') return onChange(options.emptyValue)
        onChange(number ? Number(raw) : raw)
      }}
      onBlur={(event) => onBlur(id, event.target.value)}
      onFocus={(event) => onFocus(id, event.target.value)}
    />
  )
}

function SelectWidget({ id, value, onChange, disabled, readonly, required, label, schema, options, multiple }: WidgetProps) {
  const enumOptions = options.enumOptions ?? []
  const index = enumOptionsIndexForValue(value, enumOptions, multiple)
  return (
    <select
      id={id}
      value={typeof index === 'string' ? index : (index?.[0] ?? '')}
      required={required}
      disabled={disabled || readonly}
      aria-label={label || undefined}
      aria-describedby={describedBy(id, schema)}
      onChange={(event) => onChange(enumOptionsValueForIndex(event.target.value, enumOptions, options.emptyValue))}
    >
      {enumOptions.map((option, i) => (
        <option key={i} value={String(i)}>
          {option.value === null || option.label === '' ? 'None' : option.label}
        </option>
      ))}
    </select>
  )
}

/** A whole-row checkbox: the box, then the title with its description beneath. */
function CheckboxWidget({ id, value, onChange, disabled, readonly, label, schema }: WidgetProps) {
  return (
    <label className="checkRow" htmlFor={id}>
      <input
        id={id}
        type="checkbox"
        checked={value === true}
        disabled={disabled || readonly}
        aria-labelledby={`${id}__title`}
        aria-describedby={describedBy(id, schema)}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span>
        <b id={`${id}__title`}>{label}</b>
        {schema.description && <span id={`${id}__desc`}>{schema.description}</span>}
      </span>
    </label>
  )
}

/** The `X` of a pydantic `X | None` — `anyOf: [X, {type: null}]` — or null for any other shape. */
function optionalBranch(schema: RJSFSchema): RJSFSchema | null {
  if (!Array.isArray(schema.anyOf) || schema.anyOf.length !== 2) return null
  const branches = schema.anyOf.filter((branch: RJSFSchema) => typeof branch === 'object')
  const value = branches.find((branch: RJSFSchema) => branch.type !== 'null')
  return branches.length === 2 && branches.some((branch: RJSFSchema) => branch.type === 'null') && value ? value : null
}

/** Render the value branch without changing the nullable schema used for validation or the draft.
 * An untouched null can mean "inherit"; editing an empty control creates an explicit value.
 * JSON schema enforces presence: HTML required would incorrectly reject the blank null control.
 */
function NullableField(props: FieldProps) {
  const { anyOf: _anyOf, default: _default, ...schema } = props.schema
  const { 'ui:field': _field, 'ui:fieldReplacesAnyOrOneOf': _replaces, ...uiSchema } = props.uiSchema ?? {}
  const branch = optionalBranch(props.schema)
  const { SchemaField } = props.registry.fields
  return (
    <SchemaField
      {...props}
      schema={{ ...schema, ...branch }}
      uiSchema={uiSchema}
      formData={props.formData === null ? undefined : props.formData}
      required={false}
    />
  )
}

/** `int | None`: one number input, blank meaning None, instead of a branch selector. */
function NullableNumberField({ idSchema, formData, onChange, disabled, readonly, schema, name }: FieldProps) {
  const id = idSchema.$id
  return (
    <input
      id={id}
      type="number"
      value={formData === null || formData === undefined ? '' : String(formData)}
      disabled={disabled || readonly}
      aria-label={String(schema.title ?? name)}
      aria-describedby={describedBy(id, schema)}
      data-numeric="true"
      onChange={(event) => onChange(event.target.value === '' ? null : Number(event.target.value))}
    />
  )
}

const defaults = getDefaultRegistry().templates

const plural = (entity: string) => `${entity}s`

/** Top-level fields get their cell from the section renderer; deeper ones keep RJSF's own. */
function FieldTemplate(props: FieldTemplateProps) {
  const topLevel = Object.keys(props.registry.rootSchema.properties ?? {}).some((key) => props.id === `root_${key}`)
  if (!topLevel) return <defaults.FieldTemplate {...props} />
  return (
    <>
      {props.children}
      {props.errors}
    </>
  )
}

function RemoveButton({ onClick, disabled }: { onClick: () => void; disabled?: boolean }) {
  return (
    <button type="button" className="removeRow" aria-label="Remove" disabled={disabled} onClick={onClick}>
      <I name="close" size={14} />
    </button>
  )
}

/** A list: one input per row with its remove, and the Add action as the last row. */
function ArrayFieldTemplate(props: ArrayFieldTemplateProps) {
  const entity = (props.schema as PropertyMeta).entity ?? 'entry'
  const frozen = props.disabled || props.readonly
  const add = props.canAdd && (
    <button type="button" className="addRow" disabled={frozen} onClick={props.onAddClick}>
      Add {entity}
    </button>
  )
  if (!props.items.length)
    return (
      <div className="emptyState">
        <span>No {plural(entity)} added</span>
        {add}
      </div>
    )
  return (
    <div className="listField">
      {props.items.map((item) => (
        <div key={item.key} className="listRow">
          {item.children}
          {item.hasRemove && <RemoveButton disabled={frozen} onClick={item.onDropIndexClick(item.index)} />}
        </div>
      ))}
      {add}
    </div>
  )
}

/** A mapping entry: its key, its value, its remove — the key edited in place, committed on blur. */
function WrapIfAdditionalTemplate(props: WrapIfAdditionalTemplateProps) {
  if (!(ADDITIONAL_PROPERTY_FLAG in props.schema)) return <>{props.children}</>
  const frozen = props.disabled || props.readonly
  return (
    <div className="listRow">
      <input
        className="mapKey"
        type="text"
        aria-label="Key"
        defaultValue={props.label}
        disabled={frozen}
        data-mono="true"
        onBlur={(event) => props.onKeyChange(event.target.value)}
      />
      {props.children}
      <RemoveButton disabled={frozen} onClick={props.onDropPropertyClick(props.label)} />
    </div>
  )
}

function Cell({ field, content, partner }: { field: FieldSpec; content: ReactNode; partner: ReactNode }) {
  const id = `root_${field.key}`
  return (
    <div className="fieldCell" data-field={field.key} data-span={field.span === 2 ? '2' : undefined}>
      {field.boolean ? (
        content
      ) : (
        <>
          {!field.partner?.labelled && <label htmlFor={id}>{field.title}</label>}
          {field.description && <p id={`${id}__desc`}>{field.description}</p>}
          {field.partner ? (
            field.partner.labelled ? (
              <div className="pairRow labelled">
                <div>
                  <label htmlFor={id}>{field.title}</label>
                  {content}
                </div>
                <div>
                  <label htmlFor={`root_${field.partner.key}`}>{field.partner.title}</label>
                  {partner}
                </div>
              </div>
            ) : (
              <div className="pairRow">
                {content}
                {partner}
              </div>
            )
          ) : (
            <div className="control">{content}</div>
          )}
        </>
      )}
    </div>
  )
}

function ObjectFieldTemplate(props: ObjectFieldTemplateProps) {
  if (props.idSchema.$id !== 'root') {
    if (!props.schema.additionalProperties) return <defaults.ObjectFieldTemplate {...props} />
    const entity = (props.schema as PropertyMeta).entity ?? 'entry'
    const add = (
      <button
        type="button"
        className="addRow"
        disabled={props.disabled || props.readonly}
        onClick={props.onAddClick(props.schema)}
      >
        Add {entity}
      </button>
    )
    if (props.properties.length === 0)
      return (
        <div className="emptyState">
          <span>No {plural(entity)} defined</span>
          {add}
        </div>
      )
    return (
      <div className="listField">
        {props.properties.map((property) => property.content)}
        {add}
      </div>
    )
  }
  const content = new Map(props.properties.map((property) => [property.name, property.content]))
  const sections = groupSchema(props.schema)
  return (
    <>
      {sections.map((section) => (
        <section key={section.id ?? '_'} className="configSection" aria-label={section.title ?? undefined}>
          {section.title && (
            <div className="sectionHead">
              <h3>{section.title}</h3>
              {section.description && <p>{section.description}</p>}
            </div>
          )}
          <div className="sectionCard" data-rows={section.fields.every((field) => field.boolean) ? 'true' : undefined}>
            {section.fields.map((field) => (
              <Cell
                key={field.key}
                field={field}
                content={content.get(field.key)}
                partner={field.partner ? content.get(field.partner.key) : null}
              />
            ))}
          </div>
        </section>
      ))}
    </>
  )
}

const templates = { FieldTemplate, ArrayFieldTemplate, ObjectFieldTemplate, WrapIfAdditionalTemplate }
const widgets = { TextWidget, SelectWidget, CheckboxWidget, UpDownWidget: TextWidget, URLWidget: TextWidget }
const fields = { nullable: NullableField, nullableNumber: NullableNumberField }

/**
 * Remove fixed properties, retaining the application's validation contract. Nullable fields
 * render without a branch picker, but null stays distinct from an explicit empty value.
 */
export function editableSchema(schema: RJSFSchema): RJSFSchema {
  const properties = Object.fromEntries(
    Object.entries(schema.properties ?? {})
      .filter(([, property]) => !(property && typeof property === 'object' && (property as PropertyMeta).admin_editable === false)),
  )
  return { ...schema, properties, required: schema.required?.filter((key: string) => key in properties) }
}

function uiSchemaFor(schema: RJSFSchema): UiSchema {
  const ui: UiSchema = { 'ui:submitButtonOptions': { norender: true } }
  for (const [key, property] of Object.entries(schema.properties ?? {})) {
    if (!property || typeof property !== 'object') continue
    const shape = property as RJSFSchema
    const branch = optionalBranch(shape)
    const control = branch ?? shape
    if (branch) ui[key] = {
      'ui:field': numeric(branch) ? 'nullableNumber' : 'nullable',
      'ui:fieldReplacesAnyOrOneOf': true,
      ...(branch.type === 'string' ? { 'ui:emptyValue': '' } : {}),
    }
    // Rows carry no label of their own: the field's label names the list, the key names the entry.
    if (control.type === 'array') ui[key] = { ...ui[key], items: { 'ui:label': false } }
    if (control.additionalProperties) ui[key] = { ...ui[key], additionalProperties: { 'ui:label': false } }
  }
  return ui
}

export function ConfigForm({
  id,
  schema,
  formData,
  onChange,
  onSubmit,
  disabled = false,
}: {
  id: string
  schema: RJSFSchema
  formData: Record<string, unknown>
  onChange: (data: Record<string, unknown>) => void
  onSubmit: () => void
  disabled?: boolean
}) {
  const form = useMemo(() => editableSchema(schema), [schema])
  const uiSchema = useMemo(() => uiSchemaFor(form), [form])
  return (
    <Form
      id={id}
      className="configForm"
      schema={form}
      uiSchema={uiSchema}
      validator={validator}
      templates={templates}
      widgets={widgets}
      fields={fields}
      formData={formData}
      onChange={(event) => onChange(event.formData ?? {})}
      onSubmit={onSubmit}
      disabled={disabled}
    />
  )
}
