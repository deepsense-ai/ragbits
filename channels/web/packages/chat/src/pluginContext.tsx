/** Widget-local services for plugin renderers, which live outside the plugin's Ui subtree. */
import { createContext, useCallback, useContext, useMemo } from 'react'
import type { MessageActionItem } from '@ragbits/agui-react'
import type {
    ChatPluginUiContext,
    SelectionContribution,
    SharedPluginContext,
    SlashCommand,
} from './plugins'

export const ChatPluginContext = createContext<SharedPluginContext | null>(null)

/**
 * The shared context sliced for the plugin `name`: its own feature config, a
 * `setSlashCommands` bound to its own share of the composer's menu (ADR 0158), and a
 * `setSelection` bound to its claim on the selection slot, and a `setMessageActions` bound to its
 * own list of message actions. The setters keep their identity while
 * the shared context changes, so a plugin's effect that contributes commands does not withdraw
 * and re-add them on every unrelated change.
 */
export function usePluginContextFor(
    ctx: SharedPluginContext | null,
    name: string
): ChatPluginUiContext | null {
    const contribute = ctx?.contributeSlashCommands
    const setSlashCommands = useCallback(
        (commands: readonly SlashCommand[] | undefined) => contribute?.(name, commands),
        [contribute, name]
    )
    const contributeSelection = ctx?.contributeSelection
    const setSelection = useCallback(
        (contribution: SelectionContribution | undefined) => contributeSelection?.(name, contribution),
        [contributeSelection, name]
    )
    const contributeMessageActions = ctx?.contributeMessageActions
    const setMessageActions = useCallback(
        (actions: readonly MessageActionItem[] | undefined) => contributeMessageActions?.(name, actions),
        [contributeMessageActions, name]
    )
    return useMemo(() => {
        if (!ctx) return null
        const {
            contributeSlashCommands: _commands,
            contributeSelection: _selection,
            contributeMessageActions: _actions,
            ...shared
        } = ctx
        return {
            ...shared,
            featureConfig: ctx.uiConfig.features[name],
            setSlashCommands,
            setSelection,
            setMessageActions,
        }
    }, [ctx, name, setSlashCommands, setSelection, setMessageActions])
}

/**
 * Read this widget's current context for a plugin. Static renderer components can use this
 * without being recreated when credentials, feature config or conversation state change.
 * Outside a widget there is no client context; standalone renderers must supply their own
 * services or remain read-only.
 */
export function useChatPluginContext(name: string): ChatPluginUiContext | null {
    return usePluginContextFor(useContext(ChatPluginContext), name)
}
