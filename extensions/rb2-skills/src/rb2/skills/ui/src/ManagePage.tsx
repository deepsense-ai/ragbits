/**
 * ManagePage — the Submission side of the caller's own skill, opened from a Submissions row: the
 * review of the current pull request, and the personal copy and the marketplace version on the
 * side, each with its actions. It has the skill page's header and grid, so the version switch keeps
 * the layout. One button is blue, the next step for the skill's state: View the pull
 * request when the author must act, Pull when there is no copy or the marketplace moved on, Edit
 * when the copy is the marketplace version, Submit when it is not.
 *
 * Reviewer comments and the history of earlier pull requests come later; the page links the
 * current pull request only.
 */
import { useState, type ReactNode } from 'react'
import { ShellSurfaces } from '@ragbits/chat'
import { DEFAULT_UI_TEXT, isWebUrl, OPEN_SUBMISSION_STATES, type CompanySkill, type PublishCheck, type SkillSummary, type SkillsUiText, type Submission } from './api'
import { capitalised, COMING_SOON, NARROW, Placeholder, StatusBadge, SyncPill, WithTip } from './controls'
import { ConfirmDialog } from './SkillDialogs'
import type { EditorTarget } from './SkillEditor'
import { NO_COPY, NOT_IN_MARKETPLACE, PageGrid, SkillHeader, submitBlocked, VersionSwitch, type VersionSide } from './SkillPage'
import { companyStatus, NEEDS_ACTION, personalStatus, relativeTime } from './status'
import { CHECKING, usePublishCheck } from './submit'

export interface ManagePageProps {
    name: string
    /** The caller's own company skill of this name; `null` before its first merge. */
    company: CompanySkill | null
    /** The caller's personal skill of this name: a copy of the company skill, or the one first submitted. */
    copy: SkillSummary | null
    ui?: SkillsUiText
    busy: boolean
    publishing: boolean
    shell?: ShellSurfaces
    checkPublish?: (name: string) => Promise<PublishCheck>
    onEdit?: (target: EditorTarget) => void
    /** Kept for hosts that pass it; the page no longer offers it: Pull makes the copy. */
    onEditCompany?: (skill: CompanySkill) => void
    onPull?: (name: string) => Promise<boolean>
    /** Open the Submit dialog. */
    onSubmit?: (name: string) => void
    onSwitch?: (side: VersionSide) => void
}

const CARD = 'rounded-lg border px-5 py-4'
const SECTION_TITLE = 'mb-2 text-base font-semibold'

function Chip({ children, testId }: { children: ReactNode; testId: string }) {
    return (
        <span className="inline-flex rounded bg-surface-sunken px-2 py-0.5 text-xs text-ink" data-testid={testId}>
            {children}
        </span>
    )
}

/** A card's button: blocked with its reason, or live with an optional hover that says what it does. */
function CardAction({
    label,
    ariaLabel,
    reason,
    tip,
    primary,
    danger,
    busy,
    loading = false,
    onClick,
    testId,
}: {
    label: string
    ariaLabel: string
    reason?: string | null
    tip?: string
    primary?: boolean
    danger?: boolean
    busy: boolean
    /** What the button does is not known yet: shown, disabled and marked busy. */
    loading?: boolean
    onClick?: () => void
    testId: string
}) {
    const variant = primary ? 'solid' : 'bordered'
    if (reason || !onClick) return <Placeholder label={label} reason={reason ?? COMING_SOON} ariaLabel={ariaLabel} variant={variant} size="md" testId={testId} />
    const button = (describedBy?: string) => (
        <button
            type="button"
            onClick={onClick}
            disabled={busy || loading}
            aria-busy={loading || undefined}
            aria-label={ariaLabel}
            aria-describedby={describedBy}
            className={`agui-button ${NARROW}`}
            data-variant={variant}
            data-tone={danger ? 'danger' : undefined}
            data-testid={testId}
        >
            {label}
        </button>
    )
    if (!tip) return button()
    return (
        <WithTip text={tip} testId={`${testId}-tip`}>
            {(describedBy) => button(describedBy)}
        </WithTip>
    )
}

/** What the Review box says about the current pull request, by its state. */
function reviewText(submission: Submission | null, ui: SkillsUiText, nextVersion: number | null): { title: string; text: string } {
    const noun = ui.review_noun
    if (!submission) return { title: `No open ${noun}.`, text: 'Submit your changes to open one.' }
    const pull = `${capitalised(noun)} #${submission.number}`
    if (submission.state === 'merged') {
        const version = nextVersion !== null ? `version ${nextVersion}` : 'the new version'
        return { title: `${pull} is merged.`, text: `The marketplace shows ${version} after the next sync.` }
    }
    if (submission.state === 'closed') {
        return { title: `${pull} was closed.`, text: "Read the reviewer's comments, change your copy and submit it again." }
    }
    // The default source label is no place name: "on Source" would read oddly.
    const where = ui.source_label !== DEFAULT_UI_TEXT.source_label ? ` on ${ui.source_label}` : ''
    return {
        title: `What happens on ${noun} #${submission.number}: reviewer comments, requested changes, approvals.`,
        text: `${COMING_SOON}. Until then, open the ${noun}${where}.`,
    }
}

export function ManagePage({ name, company, copy, ui = DEFAULT_UI_TEXT, busy, publishing, shell, checkPublish, onEdit, onPull, onSubmit, onSwitch }: ManagePageProps) {
    const [pulling, setPulling] = useState(false)
    const [ownShell] = useState(() => new ShellSurfaces())
    const surfaces = shell ?? ownShell
    // The copy's own pull request, else the company skill's: a first submission has only the first.
    const submission = copy?.submission ?? company?.submission ?? null
    const status = company ? companyStatus(company) : copy ? personalStatus(copy, null) : 'private'
    const sync = company && copy ? (copy.sync ?? null) : null
    const check = usePublishCheck(name, `${copy?.revision ?? ''}:${submission?.state ?? ''}`, copy && publishing ? checkPublish : undefined)
    const open = submission !== null && OPEN_SUBMISSION_STATES.includes(submission.state)
    const needsAction = NEEDS_ACTION.includes(status)
    const nextVersion = company ? company.version + 1 : null

    // Until the check answers, Submit is busy: never enabled first and blocked a moment later.
    const checking = copy !== null && check === undefined
    const submitReason = !copy ? (publishing ? 'Nothing to submit: you have no personal copy. Pull makes one.' : COMING_SOON) : submitBlocked(copy, company, publishing, check ?? null)
    const pullReason = !company
        ? 'Nothing to pull: it is not in the marketplace yet.'
        : sync === 'in_sync'
            ? `Nothing to pull: your copy is the same as version ${company.version}.`
            : null
    const editReason = !copy ? 'Nothing to edit: you have no personal copy. Pull makes one.' : onEdit ? null : COMING_SOON
    // One blue button: the pull request when the author must act, Pull when there is no copy or only
    // the marketplace moved on, Submit when the copy differs and can go, Edit otherwise. A review that is open and
    // asks nothing keeps Edit blue: the copy differs from the marketplace because it is in review.
    const primary: 'view' | 'edit' | 'pull' | 'submit' =
        needsAction && submission && isWebUrl(submission.url)
            ? 'view'
            : (!copy || sync === 'marketplace_newer') && !pullReason && onPull
              ? 'pull'
              : !submitReason && onSubmit && sync !== 'in_sync' && !open
                ? 'submit'
                : 'edit'

    const pullTip = !company
        ? undefined
        : copy
          ? `Replace your personal copy with version ${company.version} from the marketplace.`
          : `Make your personal copy from version ${company.version} in the marketplace.`
    const submitTip = open && submission
        ? `Updates ${ui.review_noun} #${submission.number}.`
        : company
          ? `Send your changes for review as version ${company.version + 1}.`
          : 'Send it for review. It reaches the marketplace after a reviewer merges it.'
    const review = reviewText(submission, ui, nextVersion)
    const personalChip = !copy
        ? 'No personal copy'
        : sync === 'in_sync' && company
          ? `Same as version ${company.version}`
          : copy.updated_at
            ? `Changed ${relativeTime(copy.updated_at)}`
            : 'Changed'

    return (
        <div className="space-y-6" data-testid="manage-page">
            <SkillHeader
                name={name}
                description={copy?.description ?? company?.description ?? ''}
                tags={copy?.tags ?? company?.tags ?? []}
                pills={
                    <>
                        {sync && company && <SyncPill name={name} sync={sync} version={company.version} align="left" side="below" />}
                        <StatusBadge name={name} status={status} submission={submission} reviewNoun={ui.review_noun} />
                    </>
                }
                actions={
                    <VersionSwitch
                        current="submission"
                        reasons={{ company: company ? null : NOT_IN_MARKETPLACE, personal: copy ? null : NO_COPY }}
                        onSwitch={onSwitch}
                    />
                }
            />
            <PageGrid
                main={
                    <section aria-label="Review">
                        <h4 className={SECTION_TITLE}>Review</h4>
                        <div className="flex flex-wrap items-center gap-4 rounded-lg border border-dashed border-line bg-surface-sunken px-4 py-3" data-testid="manage-review">
                            <div className="min-w-0 flex-1">
                                <p className="text-sm font-medium">{review.title}</p>
                                <p className="text-xs text-ink-muted">{review.text}</p>
                            </div>
                            {submission && isWebUrl(submission.url) && (
                                <a
                                    href={submission.url}
                                    target="_blank"
                                    rel="noreferrer"
                                    aria-label={`View ${ui.review_noun} #${submission.number}`}
                                    className="agui-button"
                                    data-variant={primary === 'view' ? 'solid' : 'bordered'}
                                    data-testid="manage-view-pull"
                                >
                                    View {ui.review_noun}
                                </a>
                            )}
                        </div>
                        <p className="mt-2 text-xs text-ink-muted">Going back to an older version will come later.</p>
                    </section>
                }
                side={
                    <>
                        <section aria-label="Personal" className={`${CARD} border-line`} data-testid="manage-personal">
                            <h4 className="font-semibold">Personal</h4>
                            <div className="mt-1.5">
                                <Chip testId="manage-personal-state">{personalChip}</Chip>
                            </div>
                            <p className="mt-2 text-sm text-ink-muted">Only you use it.</p>
                            <div className="mt-3 flex flex-wrap gap-2">
                                <CardAction
                                    label="Edit"
                                    ariaLabel={`Edit ${name}`}
                                    reason={editReason}
                                    primary={primary === 'edit'}
                                    busy={busy}
                                    onClick={copy && onEdit ? () => onEdit({ kind: 'edit', skill: copy }) : undefined}
                                    testId="manage-edit"
                                />
                                <CardAction
                                    label="Pull"
                                    ariaLabel={`Pull ${name}`}
                                    reason={pullReason}
                                    tip={pullTip}
                                    primary={primary === 'pull'}
                                    busy={busy}
                                    // Without a copy nothing is replaced, so Pull makes it at once.
                                    onClick={onPull && (copy ? () => setPulling(true) : () => void onPull(name))}
                                    testId="manage-pull"
                                />
                            </div>
                        </section>
                        <section aria-label="Marketplace" className={`${CARD} ${company ? 'border-line' : 'border-dashed border-line'}`} data-testid="manage-marketplace">
                            <h4 className="font-semibold">Marketplace</h4>
                            <div className="mt-1.5">
                                <Chip testId="manage-marketplace-state">{company ? `Version ${company.version}` : 'Not in the marketplace yet'}</Chip>
                            </div>
                            <p className="mt-2 text-sm text-ink-muted">{company ? `What everyone in ${ui.organization} uses.` : 'It appears after a reviewer merges it.'}</p>
                            <div className="mt-3 flex flex-wrap gap-2">
                                <CardAction
                                    label="Submit"
                                    ariaLabel={`Submit ${name}`}
                                    reason={submitReason}
                                    tip={checking ? CHECKING : submitTip}
                                    primary={primary === 'submit'}
                                    busy={busy}
                                    loading={checking}
                                    onClick={onSubmit && (() => onSubmit(name))}
                                    testId="manage-submit"
                                />
                                <Placeholder label="Remove" ariaLabel={`Remove ${name} from the marketplace`} variant="bordered" size="md" testId="manage-remove" />
                            </div>
                        </section>
                    </>
                }
            />
            {company && copy && onPull && (
                <ConfirmDialog
                    shell={surfaces}
                    id="skills.pull"
                    open={pulling}
                    title={`Pull version ${company.version}?`}
                    text={`Your personal copy is replaced with version ${company.version} from the marketplace.${
                        sync === 'personal_ahead' || sync === 'both_changed' ? ' Your changes in it are lost.' : ''
                    }`}
                    action="Pull"
                    actionLabel={`Confirm pull ${name}`}
                    busy={busy}
                    onConfirm={() => {
                        setPulling(false)
                        void onPull(name)
                    }}
                    onClose={() => setPulling(false)}
                    testId="skill-pull-confirm"
                />
            )}
        </div>
    )
}
