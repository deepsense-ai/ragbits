/** Widget-local services for plugin renderers, which live outside the plugin's Ui subtree. */
import { createContext, useCallback, useContext, useMemo } from 'react'
import type { ChatPluginUiContext, SharedPluginContext, SlashCommand } from './plugins'

export const ChatPluginContext = createContext<SharedPluginContext | null>(null)

/**
 * The shared context sliced for the plugin `name`: its own feature config, and a
 * `setSlashCommands` bound to its own share of the composer's menu (ADR 0158). The setter keeps
 * its identity while the shared context changes, so a plugin's effect that contributes commands
 * does not withdraw and re-add them on every unrelated change.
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
    return useMemo(() => {
        if (!ctx) return null
        const { contributeSlashCommands: _bound, ...shared } = ctx
        return { ...shared, featureConfig: ctx.uiConfig.features[name], setSlashCommands }
    }, [ctx, name, setSlashCommands])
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
