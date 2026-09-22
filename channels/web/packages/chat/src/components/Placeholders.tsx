/**
 * PROTOTYPE — controls that are drawn but not wired, so the three homes of ADR 0142 can be judged
 * with their intended contents in place. Each press raises a "coming soon" notice. Every entry here
 * is either deleted or replaced by a real feature (a workspace entry, a conversation action, a turn control);
 * nothing else should grow in this file.
 */
import { HeaderAction, WorkspaceItem } from '../extension/workspace'
import { useHasScope } from '../scopes'
import { useToast } from './Toast'

/** The scope that shows the preview controls — declared by the application with the permissions
 *  extension, conferred by role and revocable per user from the console. */
export const PREVIEW_SCOPE = 'ui:preview'

const soon = (label: string) => `${label} — coming soon`

/** Conversation actions the header will carry: what this chat cost, and taking it elsewhere. */
export function HeaderPlaceholders() {
    const { notify } = useToast()
    const allowed = useHasScope(PREVIEW_SCOPE)
    if (!allowed) return null
    return (
        <>
            <HeaderAction icon="bar-chart" label="Usage" testId="placeholder-usage" onPress={() => notify(soon('Usage'))} />
            <HeaderAction icon="download" label="Export" testId="placeholder-export" onPress={() => notify(soon('Export'))} />
        </>
    )
}

const WORKSPACE = [
    { icon: 'clock', label: 'Scheduled tasks', testId: 'placeholder-scheduled-tasks' },
    { icon: 'flag', label: 'Take a tour', testId: 'placeholder-tour' },
    { icon: 'megaphone', label: "What's new", testId: 'placeholder-whats-new' },
] as const

/** Workspace entries that do not depend on the open chat — rendered after the plugins' slot in the
 *  rail foot and in the header's overflow menu alike. */
export function WorkspacePlaceholders() {
    const { notify } = useToast()
    const allowed = useHasScope(PREVIEW_SCOPE)
    if (!allowed) return null
    return (
        <div className="agui-workspace-own">
            {WORKSPACE.map((entry) => (
                <WorkspaceItem
                    key={entry.label}
                    icon={entry.icon}
                    label={entry.label}
                    testId={entry.testId}
                    onPress={() => notify(soon(entry.label))}
                />
            ))}
        </div>
    )
}
