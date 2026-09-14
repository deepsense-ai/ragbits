/** Widget-local services for plugin renderers, which live outside the plugin's Ui subtree. */
import { createContext, useContext, useMemo } from 'react'
import type { ChatPluginUiContext } from './plugins'

export const ChatPluginContext = createContext<Omit<ChatPluginUiContext, 'featureConfig'> | null>(null)

/**
 * Read this widget's current context for a plugin. Static renderer components can use this
 * without being recreated when credentials, feature config or conversation state change.
 * Outside a widget there is no client context; standalone renderers must supply their own
 * services or remain read-only.
 */
export function useChatPluginContext(name: string): ChatPluginUiContext | null {
    const ctx = useContext(ChatPluginContext)
    return useMemo(
        () => ctx ? { ...ctx, featureConfig: ctx.uiConfig.features[name] } : null,
        [ctx, name]
    )
}
