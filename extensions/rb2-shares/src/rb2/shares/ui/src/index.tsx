/**
 * The shares extension's frontend plugin. For the owner: a header action on a conversation they
 * own — "Share", or once anyone has access "Shared" with their faces — opening the extension's
 * share dialog, which the conversation list's Share opens too (`SHARE_CONVERSATION_REQUEST`). For
 * a recipient: a line above the transcript saying who shared it and when, with a way to drop it
 * from their list.
 *
 * Lives with the extension that owns the share routes; `ragbits-ui build` compiles it into the app
 * bundle, and the server enables it by listing `shares` in `ui.plugins`. The owner's side renders
 * nothing for a fresh chat with no conversation yet, and under the dev escape hatch, where every
 * share route answers 503.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { HistoryClient, type ConversationShares } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'
import {
    HeaderActionPortal,
    SHARE_CONVERSATION_REQUEST,
    useOpenRequest,
    type ChatPlugin,
    type ChatPluginUiContext,
    type ShareConversationRequest,
} from '@ragbits/chat'
import { createPortal } from 'react-dom'
import { Icon, Presence } from '@ragbits/agui-react'
import { leaveSharedConversation, parseSharesConfig, type ShareApiConfig } from './api'
import { Avatar } from './people'
import { RecipientBanner } from './RecipientBanner'
import { ShareDialog } from './ShareDialog'

/** At most this many faces on the header action; the rest is a "+N". */
const FACES = 3

function SharesUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseSharesConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const apiConfig: ShareApiConfig = useMemo(
        () => ({ apiUrl: ctx.apiUrl, authHeaders: ctx.authHeaders, onAuthError: ctx.onAuthError }),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const liveTitle = useChatSelector(ctx.store, (state) => state.conversation.title)
    // The dialog's conversation: the open one from the header, any owned one from the list.
    const [target, setTarget] = useState<ShareConversationRequest | null>(null)
    const [reach, setReach] = useState<ConversationShares | null>(null)
    const [reachTick, setReachTick] = useState(0)

    // Sharing needs a real principal: real auth, or a bearer token in embedded mode.
    const realPrincipal = !!ctx.authHeaders || ctx.uiConfig.authEnabled
    const ownsOpen = !!config && realPrincipal && !!threadId && !ctx.sharedWithMe && !ctx.readOnly

    useOpenRequest(
        ctx.shell,
        config && realPrincipal ? SHARE_CONVERSATION_REQUEST : null,
        useCallback((detail?: unknown) => setTarget(detail as ShareConversationRequest), [])
    )

    // Who the open conversation reaches, for the header action's faces.
    useEffect(() => {
        if (!ownsOpen || !threadId) {
            setReach(null)
            return
        }
        let cancelled = false
        client
            .listShares(threadId)
            .then((shares) => !cancelled && setReach(shares))
            .catch(() => !cancelled && setReach(null))
        return () => {
            cancelled = true
        }
    }, [client, ownsOpen, threadId, reachTick])

    const close = useCallback(() => setTarget(null), [])
    const changed = useCallback(() => {
        setReachTick((n) => n + 1)
        ctx.refreshConversations?.()
    }, [ctx])

    if (!config || !realPrincipal) return null

    const Title = ctx.renderers?.conversationTitle
    const openTitle = liveTitle ?? ctx.openedConversation?.replay.title ?? null
    const titleNode = (title: string | null) => (title === null ? null : Title ? <Title title={title} /> : title)
    const people = reach
        ? [
              ...reach.shares.map((s) => ({ key: s.granteeUserId, label: s.name || s.email || s.granteeUserId })),
              ...reach.pending.map((p) => ({ key: p.email, label: p.email })),
          ]
        : []
    const linked = !!reach?.link
    const reachText = [
        people.length > 0 && `${people.length} ${people.length === 1 ? 'person' : 'people'}`,
        linked && 'anyone in your organization with the link',
    ]
        .filter(Boolean)
        .join(' and ')

    return (
        <>
            {ownsOpen && threadId && (
                <HeaderActionPortal ctx={ctx}>
                    <button
                        type="button"
                        className="agui-button"
                        data-variant="light"
                        data-testid="shares-header-action"
                        onClick={() => setTarget({ conversationId: threadId, title: openTitle })}
                        title={reachText ? `Shared with ${reachText}` : 'Share'}
                        aria-label={reachText ? `Shared with ${reachText}. Manage sharing` : 'Share'}
                    >
                        {people.length > 0 ? (
                            <span className="flex" aria-hidden="true">
                                {people.slice(0, people.length > FACES ? FACES - 1 : FACES).map((who, index) => (
                                    <span key={who.key} className={`rounded-full ring-2 ring-paper ${index ? '-ml-1' : ''}`}>
                                        <Avatar label={who.label} size={22} />
                                    </span>
                                ))}
                                {people.length > FACES && (
                                    <span className="-ml-1 inline-flex h-[22px] min-w-[22px] items-center justify-center rounded-full bg-surface-sunken px-1 text-[10px] font-semibold text-ink-muted ring-2 ring-paper">
                                        +{people.length - (FACES - 1)}
                                    </span>
                                )}
                            </span>
                        ) : (
                            <Icon name={linked ? 'users' : 'share'} />
                        )}
                        <span className="hidden text-sm sm:inline">{reachText ? 'Shared' : 'Share'}</span>
                    </button>
                </HeaderActionPortal>
            )}
            {/* Only a personal grant has a sharer and a date, and only it can be removed from your list;
                a conversation reached through the org link gets no banner. */}
            {ctx.sharedWithMe &&
                threadId &&
                ctx.openedConversation?.replay.sharedAt &&
                ctx.slots.conversationTop &&
                createPortal(
                    <RecipientBanner
                        sharedBy={ctx.openedConversation?.replay.sharedBy ?? null}
                        sharedAt={ctx.openedConversation.replay.sharedAt}
                        canReply={!ctx.readOnly}
                        compact={ctx.variant === 'embedded'}
                        onLeave={async () => {
                            await leaveSharedConversation(apiConfig, threadId)
                            ctx.refreshConversations?.()
                            ctx.newConversation?.()
                        }}
                    />,
                    ctx.slots.conversationTop
                )}
            <Presence show={target !== null}>
                {target && (
                    <ShareDialog
                        client={client}
                        conversationId={target.conversationId}
                        conversationTitle={titleNode(target.title) ?? null}
                        orgLinks={config.orgLinks}
                        allowReplyGrants={config.allowReplyGrants}
                        notifies={config.notifies}
                        recipientNote={config.recipientNote}
                        recipientDomains={config.recipientDomains}
                        suggestApi={config.userSuggest ? apiConfig : null}
                        conversationHref={ctx.conversationHref?.(target.conversationId) ?? null}
                        onChanged={changed}
                        onClose={close}
                    />
                )}
            </Presence>
        </>
    )
}

const plugin: ChatPlugin = { name: 'shares', Ui: SharesUi }
export default plugin

export { ShareDialog, ShareForm, shareUrl, type ShareDialogProps } from './ShareDialog'
export { RecipientPicker, type RecipientPickerProps } from './RecipientPicker'
export { RecipientBanner } from './RecipientBanner'
export {
    leaveSharedConversation,
    parseSharesConfig,
    suggestUsers,
    type ShareApiConfig,
    type SharesConfig,
    type SuggestedUser,
} from './api'
