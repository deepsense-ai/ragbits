/**
 * The shares extension's frontend plugin: a header "Share" action on a conversation the caller
 * owns, opening the extension's own share dialog — with the server's recipient suggestions when
 * it has an address book (`features.shares.user_suggest`), and the org link when the application
 * allows it (`features.shares.org_links`).
 *
 * Lives with the extension that owns the share routes; `ragbits-ui build` compiles it into the app
 * bundle, and the server enables it by listing `shares` in `ui.plugins`. Renders nothing for a
 * conversation shared *with* the caller, for a fresh chat with no conversation yet, and under the
 * dev escape hatch, where every share route answers 503.
 */
import { useCallback, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { HistoryClient } from '@ragbits/agui'
import { Icon, useChatSelector } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { parseSharesConfig, type ShareApiConfig } from './api'
import { ShareDialog } from './ShareDialog'

function SharesUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseSharesConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const conversationId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const [open, setOpen] = useState(false)
    const close = useCallback(() => setOpen(false), [])

    // Sharing needs a real principal: real auth, or a bearer token in embedded mode.
    const realPrincipal = !!ctx.authHeaders || ctx.uiConfig.authEnabled
    if (!config || !realPrincipal || !conversationId || ctx.sharedWithMe || ctx.readOnly) return null

    const suggestApi: ShareApiConfig | null = config.userSuggest
        ? { apiUrl: ctx.apiUrl, authHeaders: ctx.authHeaders, onAuthError: ctx.onAuthError }
        : null

    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={() => setOpen(true)}
                        title="Share this conversation"
                        aria-label="Share this conversation"
                        className="agui-button"
                        data-variant="light"
                        data-icon-only
                    >
                        <Icon name="share" />
                    </button>,
                    ctx.slots.headerActions
                )}
            {open && (
                <ShareDialog
                    client={client}
                    conversationId={conversationId}
                    conversationTitle={null}
                    orgLinks={config.orgLinks}
                    suggestApi={suggestApi}
                    onClose={close}
                />
            )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'shares', Ui: SharesUi }
export default plugin

export { ShareDialog, ShareForm, shareUrl, type ShareDialogProps } from './ShareDialog'
export { RecipientPicker, type RecipientPickerProps } from './RecipientPicker'
export {
    leaveSharedConversation,
    parseSharesConfig,
    suggestUsers,
    type ShareApiConfig,
    type SuggestedUser,
} from './api'
